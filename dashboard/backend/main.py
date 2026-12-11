"""CLI entry point for the dashboard backend server."""

import sys

import uvicorn
from app.config import DashboardConfigError, settings


def main():
    """Run the dashboard backend server."""
    try:
        settings.validate_access_control()
    except DashboardConfigError as e:
        # The app also checks this at startup; failing here gives a clean message.
        print(f"Refusing to start the PyWorkflow dashboard: {e}", file=sys.stderr)
        sys.exit(2)

    uvicorn.run(
        "app.server:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
    )


if __name__ == "__main__":
    main()
