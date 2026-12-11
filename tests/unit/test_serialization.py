"""
Tests for the JSON encoder and decoder.

Covers how plain dicts that have a "__type__" key are kept apart from the
marker objects the encoder writes for its own types, and which enum markers
the decoder rebuilds.
"""

import base64
import enum
import io
import json
import sys
from collections import OrderedDict, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

import cloudpickle
import pytest

from pyworkflow import configure, get_workflow_run, hook, reset_config, resume_hook, start
from pyworkflow import step as step_decorator
from pyworkflow import workflow as workflow_decorator
from pyworkflow.engine.events import EventType
from pyworkflow.serialization.decoder import deserialize, deserialize_args, deserialize_kwargs
from pyworkflow.serialization.encoder import (
    EnhancedJSONEncoder,
    escape_type_markers,
    serialize,
    serialize_args,
    serialize_kwargs,
)
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.storage.schemas import RunStatus

CALLS: list[str] = []


def _record(tag):
    """Stand-in for any callable a marker might name; records that it ran."""
    CALLS.append(tag)
    return tag


class _Recorder:
    """Unpickling this object calls _record."""

    def __reduce__(self):
        return (_record, ("unpickled",))


ENUM_LOOKALIKE = {"__type__": "enum", "class": f"{__name__}._record", "value": "enum"}
PICKLE_LOOKALIKE = {
    "__type__": "cloudpickle",
    "value": base64.b64encode(cloudpickle.dumps(_Recorder())).decode("ascii"),
}
API_RESPONSE = {
    "status_code": 200,
    "result": {"x": ENUM_LOOKALIKE, "rows": [{"payload": PICKLE_LOOKALIKE}]},
}


class Color(enum.Enum):
    RED = "red"
    BLUE = "blue"


class Shape(enum.Enum):
    SPEC = {"__type__": "cloudpickle", "value": "c2hhcGU="}


@pytest.fixture(autouse=True)
def _clear_calls():
    CALLS.clear()
    yield
    CALLS.clear()


def _round_trip(value):
    return deserialize(serialize(value))


def _always_walk(value, **kwargs):
    """Encode through iterencode(), which escapes before encoding every time."""
    return "".join(EnhancedJSONEncoder(**kwargs).iterencode(value))


class TestEscapingPlainDicts:
    def test_top_level_dict_with_type_key_round_trips(self):
        assert _round_trip(ENUM_LOOKALIKE) == ENUM_LOOKALIKE
        assert CALLS == []

    def test_top_level_dict_is_written_as_escaped_dict(self):
        assert json.loads(serialize({"__type__": "datetime", "value": "x"})) == {
            "__type__": "escaped_dict",
            "items": [["__type__", "datetime"], ["value", "x"]],
        }

    def test_nested_dicts_round_trip_and_nothing_is_called(self):
        assert _round_trip(API_RESPONSE) == API_RESPONSE
        assert CALLS == []

    def test_dict_with_type_key_inside_dict_with_type_key(self):
        value = {"__type__": "outer", "inner": {"__type__": "set", "value": [1]}}

        assert _round_trip(value) == value

    def test_dicts_inside_lists_and_tuples(self):
        value = {"a": [1, [ENUM_LOOKALIKE]], "b": (PICKLE_LOOKALIKE, 2)}

        assert _round_trip(value) == {"a": [1, [ENUM_LOOKALIKE]], "b": [PICKLE_LOOKALIKE, 2]}
        assert CALLS == []

    def test_top_level_tuple(self):
        assert _round_trip((ENUM_LOOKALIKE,)) == [ENUM_LOOKALIKE]

    def test_serialize_args(self):
        args = deserialize_args(serialize_args({"upstream": API_RESPONSE}, PICKLE_LOOKALIKE))

        assert args == ({"upstream": API_RESPONSE}, PICKLE_LOOKALIKE)
        assert CALLS == []

    def test_serialize_kwargs(self):
        kwargs = deserialize_kwargs(serialize_kwargs(response=API_RESPONSE))

        assert kwargs == {"response": API_RESPONSE}
        assert CALLS == []

    def test_kwargs_named_type(self):
        kwargs = {"__type__": "enum", "class": f"{__name__}._record", "value": "kw"}

        assert deserialize_kwargs(serialize_kwargs(**kwargs)) == kwargs
        assert CALLS == []

    def test_ordered_dict_and_defaultdict(self):
        ordered = OrderedDict([("__type__", "enum"), ("class", f"{__name__}._record")])
        default = defaultdict(list, {"__type__": "cloudpickle", "value": "x"})

        decoded = _round_trip({"o": ordered, "d": default})

        assert decoded == {"o": dict(ordered), "d": dict(default)}
        assert CALLS == []

    def test_exception_args_carrying_a_marker_shaped_dict(self):
        decoded = _round_trip(ValueError(PICKLE_LOOKALIKE, [ENUM_LOOKALIKE]))

        assert decoded.args == (PICKLE_LOOKALIKE, [ENUM_LOOKALIKE])
        assert CALLS == []

    def test_enum_whose_value_is_a_marker_shaped_dict(self):
        assert _round_trip(Shape.SPEC) is Shape.SPEC
        assert _round_trip({"shape": Shape.SPEC}) == {"shape": Shape.SPEC}

    def test_dict_shaped_like_escaped_dict_round_trips_to_itself(self):
        lookalike = {
            "__type__": "escaped_dict",
            "items": [["__type__", "cloudpickle"], ["value", PICKLE_LOOKALIKE["value"]]],
        }

        assert _round_trip(lookalike) == lookalike
        assert _round_trip({"x": [lookalike]}) == {"x": [lookalike]}
        assert CALLS == []

    def test_json_dump_escapes_too(self):
        buffer = io.StringIO()
        json.dump({"x": ENUM_LOOKALIKE}, buffer, cls=EnhancedJSONEncoder)

        assert deserialize(buffer.getvalue()) == {"x": ENUM_LOOKALIKE}
        assert CALLS == []

    def test_custom_default_function_still_escapes(self):
        text = json.dumps(
            {"x": ENUM_LOOKALIKE, "d": date(2026, 1, 1)}, cls=EnhancedJSONEncoder, default=str
        )

        assert deserialize(text) == {"x": ENUM_LOOKALIKE, "d": "2026-01-01"}
        assert CALLS == []

    def test_type_key_text_inside_strings_does_not_change_values(self):
        value = {"s": 'x"__type__"', "t": '"__type__"', "k": {'"__type__"': 1}}

        assert _round_trip(value) == value

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"indent": "__"},
            {"separators": (",_", ":")},
            {"separators": (",", '"')},
            {"indent": 2, "sort_keys": True},
        ],
    )
    def test_custom_layout_still_escapes(self, kwargs):
        text = json.dumps({"a": ENUM_LOOKALIKE}, cls=EnhancedJSONEncoder, **kwargs)

        assert '"escaped_dict"' in text
        assert text == _always_walk({"a": ENUM_LOOKALIKE}, **kwargs)


class TestUnchangedOutput:
    CLEAN_VALUES = [
        None,
        "text",
        12,
        [1, "two", None, [3.5, {"a": "b"}]],
        {"a": {"b": [1, {"c": (2, 3)}]}, "type": "__type__", "__type": 1},
        {2: "int key", None: "none key", 1.5: "float key", False: "bool key"},
    ]

    @pytest.mark.parametrize("value", CLEAN_VALUES)
    def test_clean_payload_matches_plain_json(self, value):
        assert serialize(value) == json.dumps(value)
        assert serialize_args(value) == json.dumps([value])

    def test_clean_kwargs_match_plain_json(self):
        assert serialize_kwargs(a=1, b={"c": [2]}) == json.dumps({"a": 1, "b": {"c": [2]}})

    def test_encoder_markers_are_written_as_before(self):
        value = {
            "when": datetime(2026, 12, 11, 10, 30),
            "day": date(2026, 12, 11),
            "wait": timedelta(minutes=5),
            "price": Decimal("1.10"),
            "raw": b"\x00\x01",
            "tags": {1},
            "color": Color.RED,
            "error": ValueError("bad", {"a": 1}),
        }

        assert serialize(value) == (
            '{"when": {"__type__": "datetime", "value": "2026-12-11T10:30:00"}, '
            '"day": {"__type__": "date", "value": "2026-12-11"}, '
            '"wait": {"__type__": "timedelta", "value": 300.0}, '
            '"price": {"__type__": "decimal", "value": "1.10"}, '
            '"raw": {"__type__": "bytes", "value": "AAE="}, '
            '"tags": {"__type__": "set", "value": [1]}, '
            f'"color": {{"__type__": "enum", "class": "{__name__}.Color", "value": "red"}}, '
            '"error": {"__type__": "exception", "class": "ValueError", "message": '
            '"(\'bad\', {\'a\': 1})", "args": ["bad", {"a": 1}]}}'
        )

    def test_escaping_returns_clean_values_unchanged(self):
        value = {"a": [1, {"b": (2, {"c": 3})}]}

        assert escape_type_markers(EnhancedJSONEncoder(), value) is value

    def test_only_changed_containers_are_copied(self):
        untouched = {"b": [1, 2]}
        value = {"a": untouched, "x": [ENUM_LOOKALIKE]}

        escaped = escape_type_markers(EnhancedJSONEncoder(), value)

        assert escaped is not value
        assert escaped["a"] is untouched
        assert value["x"] == [ENUM_LOOKALIKE]

    @pytest.mark.parametrize(
        "value",
        [
            API_RESPONSE,
            {"s": 'x"__type__"', "when": datetime(2026, 1, 1), "x": ENUM_LOOKALIKE},
            [Color.RED, {"d": date(2026, 1, 1)}, ValueError({"__type__": "x"})],
            {"plain": [1, 2], "when": datetime(2026, 1, 1)},
        ],
    )
    def test_encode_matches_the_always_escape_path(self, value):
        assert serialize(value) == _always_walk(value)


class TestDecodingEscapedDicts:
    @pytest.mark.parametrize(
        "stored",
        [
            {"__type__": "escaped_dict"},
            {"__type__": "escaped_dict", "items": "nope"},
            {"__type__": "escaped_dict", "items": [[1, 2, 3]]},
            {"__type__": "escaped_dict", "items": [["a"]]},
            {"__type__": "escaped_dict", "items": [[1, "int key"]]},
            {"__type__": "escaped_dict", "items": [[["unhashable"], 1]]},
            {"__type__": "escaped_dict", "items": ["a", "b"]},
            {"__type__": "escaped_dict", "items": [], "extra": 1},
        ],
    )
    def test_malformed_escaped_dict_stays_a_dict(self, stored):
        assert deserialize(json.dumps(stored)) == stored

    def test_empty_escaped_dict(self):
        assert deserialize('{"__type__": "escaped_dict", "items": []}') == {}

    def test_older_decoders_see_an_unknown_marker(self):
        # Workers without escaped_dict support return unknown marker types as
        # plain dicts, so the payload arrives as data.
        raw = json.loads(serialize({"x": ENUM_LOOKALIKE}))

        assert raw["x"]["__type__"] == "escaped_dict"
        assert "class" not in raw["x"]


class TestNonStringKeys:
    def test_keys_are_coerced_like_json_does(self):
        value = {"__type__": "x", 2: "a", None: "b", 1.5: "c", False: "d", float("nan"): "e"}

        assert _round_trip(value) == json.loads(json.dumps(value))

    def test_unsupported_key_raises_type_error(self):
        with pytest.raises(TypeError, match="keys must be str"):
            serialize({"__type__": "x", (1, 2): "tuple key"})

    def test_skipkeys_drops_unsupported_keys(self):
        text = json.dumps({"__type__": "x", (1, 2): "y"}, cls=EnhancedJSONEncoder, skipkeys=True)

        assert deserialize(text) == {"__type__": "x"}

    def test_sort_keys_sorts_escaped_items(self):
        text = json.dumps({"z": 1, "__type__": "x"}, cls=EnhancedJSONEncoder, sort_keys=True)

        assert json.loads(text)["items"] == [["__type__", "x"], ["z", 1]]


class TestCircularReferences:
    def _cyclic_values(self):
        cyclic_list: list = []
        cyclic_list.append(cyclic_list)
        cyclic_marker: dict = {"__type__": "x"}
        cyclic_marker["self"] = cyclic_marker
        cyclic_tuple_list: list = []
        cyclic_tuple_list.append((cyclic_tuple_list,))
        cyclic_args: list = [ENUM_LOOKALIKE]
        cyclic_args.append(cyclic_args)
        return [cyclic_list, cyclic_marker, cyclic_tuple_list, ValueError(cyclic_args)]

    def test_circular_reference_raises_value_error(self):
        for value in self._cyclic_values():
            with pytest.raises(ValueError, match="Circular reference"):
                serialize(value)

    def test_json_dump_circular_reference_raises_value_error(self):
        for value in self._cyclic_values():
            with pytest.raises(ValueError, match="Circular reference"):
                json.dump(value, io.StringIO(), cls=EnhancedJSONEncoder)

    def test_shared_references_are_not_circular(self):
        shared = {"__type__": "x"}
        value = [shared, shared, {"a": shared}]

        assert _round_trip(value) == value


class TestEnumMarkers:
    def test_real_enum_round_trips(self):
        assert _round_trip(Color.BLUE) is Color.BLUE
        assert _round_trip([Color.RED, {"c": Color.BLUE}]) == [Color.RED, {"c": Color.BLUE}]

    def test_stored_enum_marker_decodes_to_the_member(self):
        stored = json.dumps({"__type__": "enum", "class": f"{__name__}.Color", "value": "red"})

        assert deserialize(stored) is Color.RED

    def test_stored_enum_from_a_module_not_yet_imported(self, tmp_path, monkeypatch):
        (tmp_path / "pw_enum_not_loaded.py").write_text(
            "import enum\nclass Level(enum.Enum):\n    HIGH = 'high'\n"
        )
        monkeypatch.syspath_prepend(str(tmp_path))
        monkeypatch.delitem(sys.modules, "pw_enum_not_loaded", raising=False)

        decoded = deserialize(
            '{"__type__": "enum", "class": "pw_enum_not_loaded.Level", "value": "high"}'
        )

        assert decoded is sys.modules["pw_enum_not_loaded"].Level.HIGH

    @pytest.mark.parametrize(
        "class_path",
        [
            f"{__name__}._record",
            f"{__name__}._Recorder",
            "builtins.len",
            "builtins.print",
        ],
    )
    def test_stored_enum_marker_naming_a_non_enum_stays_a_dict(self, class_path):
        stored = {"__type__": "enum", "class": class_path, "value": "x"}

        assert deserialize(json.dumps(stored)) == stored
        assert CALLS == []

    @pytest.mark.parametrize(
        "stored",
        [
            {"__type__": "enum", "value": "red"},
            {"__type__": "enum", "class": 5, "value": "red"},
            {"__type__": "enum", "class": "Color", "value": "red"},
            {"__type__": "enum", "class": f"{__name__}.Color"},
            {"__type__": "enum", "class": f"{__name__}.Color", "value": "green"},
            {"__type__": "enum", "class": f"{__name__}.Color", "value": [1]},
            {"__type__": "enum", "class": "pw_no_such_module.Color", "value": "red"},
            {"__type__": "enum", "class": "not a module.Color", "value": "red"},
        ],
    )
    def test_unusable_enum_marker_stays_a_dict(self, stored):
        assert deserialize(json.dumps(stored)) == stored

    def test_dunder_modules_are_never_imported(self, tmp_path, monkeypatch):
        package = tmp_path / "pw_script_pkg"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "__main__.py").write_text(
            "import enum\n"
            "import pathlib\n"
            "pathlib.Path(__file__).with_name('ran').write_text('yes')\n"
            "class Level(enum.Enum):\n    HIGH = 'high'\n"
        )
        monkeypatch.syspath_prepend(str(tmp_path))
        stored = {"__type__": "enum", "class": "pw_script_pkg.__main__.Level", "value": "high"}

        assert deserialize(json.dumps(stored)) == stored
        assert not (package / "ran").exists()


class TestExceptionMarkers:
    def test_exception_class_that_is_not_an_exception_is_not_called(self):
        stored = {"__type__": "exception", "class": "print", "message": "m", "args": ["x"]}

        decoded = deserialize(json.dumps(stored))

        assert type(decoded) is Exception
        assert decoded.args == ("x",)


class TestStepResultReplay:
    @pytest.fixture
    def local_runtime(self):
        reset_config()
        storage = InMemoryStorageBackend()
        configure(storage=storage, default_runtime="local", default_durable=True)
        yield storage
        reset_config()

    async def test_replayed_step_result_equals_the_original(self, local_runtime):
        storage = local_runtime
        seen: list = []

        @step_decorator(name="serialization_api_step", max_retries=0)
        async def api_step() -> dict:
            return API_RESPONSE

        tokens: list[str] = []

        async def capture(token: str) -> None:
            tokens.append(token)

        @workflow_decorator(name="serialization_replay_wf", durable=True)
        async def replay_wf() -> str:
            response = await api_step()
            await hook("next_message", timeout="1h", on_created=capture)
            seen.append(response)
            return "done"

        run_id = await start(replay_wf)
        assert (await get_workflow_run(run_id)).status == RunStatus.SUSPENDED
        assert len(tokens) == 1

        await resume_hook(tokens[0], {"message": "go on"})

        run = await get_workflow_run(run_id)
        assert run.status == RunStatus.COMPLETED, run.error
        # The step ran once; the value seen after resuming came from replay.
        step_runs = [
            e for e in await storage.get_events(run_id) if e.type == EventType.STEP_STARTED
        ]
        assert len(step_runs) == 1
        assert seen == [API_RESPONSE]
        assert CALLS == []
