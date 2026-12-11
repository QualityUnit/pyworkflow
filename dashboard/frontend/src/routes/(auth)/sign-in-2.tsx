import { createFileRoute, redirect } from '@tanstack/react-router'

// The dashboard has a single sign-in page (API token); keep this template URL working.
export const Route = createFileRoute('/(auth)/sign-in-2')({
  beforeLoad: () => {
    throw redirect({ to: '/sign-in', replace: true })
  },
})
