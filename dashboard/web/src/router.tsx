import {
  Outlet,
  createRootRouteWithContext,
  createRoute,
  createRouter,
  redirect,
  type ErrorComponentProps,
} from '@tanstack/react-router'
import type { QueryClient } from '@tanstack/react-query'
import { AuthError } from './api/client'
import { meQuery } from './api/queries'
import { AppShell } from './components/AppShell'
import { Banner, Button, Page } from './components/ui'
import { queryClient } from './queryClient'
import { HomePage } from './pages/HomePage'
import { LoginPage } from './pages/LoginPage'
import { NotFound } from './pages/NotFound'
import { ThreadPage } from './pages/thread/ThreadPage'
import { ThreadsPage } from './pages/ThreadsPage'
import { UsagePage } from './pages/UsagePage'
import { UsersPage } from './pages/UsersPage'

function RouteError({ error, reset }: ErrorComponentProps) {
  return (
    <Page title="Something went wrong">
      <Banner tone="critical" title="This page failed to load">
        {error instanceof Error ? error.message : String(error)}
      </Banner>
      <div className="mt-3">
        <Button onClick={reset}>Try again</Button>
      </div>
    </Page>
  )
}

const rootRoute = createRootRouteWithContext<{ queryClient: QueryClient }>()({
  component: Outlet,
  notFoundComponent: NotFound,
})

const loginRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/login',
  validateSearch: (s: Record<string, unknown>) => ({ redirect: typeof s.redirect === 'string' ? s.redirect : undefined }),
  component: LoginPage,
})

const appRoute = createRoute({
  getParentRoute: () => rootRoute,
  id: 'app',
  beforeLoad: async ({ context, location }) => {
    try {
      const me = await context.queryClient.ensureQueryData(meQuery)
      return { me }
    } catch (e) {
      if (e instanceof AuthError) throw redirect({ to: '/login', search: { redirect: location.href } })
      throw e
    }
  },
  component: () => (
    <AppShell>
      <Outlet />
    </AppShell>
  ),
  errorComponent: (p) => (
    <AppShell>
      <RouteError {...p} />
    </AppShell>
  ),
  notFoundComponent: NotFound,
})

const homeRoute = createRoute({ getParentRoute: () => appRoute, path: '/', component: HomePage, errorComponent: RouteError })

export interface ThreadsSearch {
  q?: string
  tab?: 'active' | 'all'
  everyone?: boolean
}

const threadsRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/threads',
  validateSearch: (s: Record<string, unknown>): ThreadsSearch => ({
    q: typeof s.q === 'string' && s.q ? s.q : undefined,
    tab: s.tab === 'active' ? 'active' : s.tab === 'all' ? 'all' : undefined,
    everyone: s.everyone === true || s.everyone === 'true' ? true : undefined,
  }),
  component: ThreadsPage,
  errorComponent: RouteError,
})

export interface ThreadSearch {
  job?: string
  tab?: 'timeline' | 'changes' | 'plan' | 'task'
}

const threadRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/threads/$sessionId',
  validateSearch: (s: Record<string, unknown>): ThreadSearch => ({
    job: typeof s.job === 'string' ? s.job : undefined,
    tab: ['timeline', 'changes', 'plan', 'task'].includes(String(s.tab)) ? (s.tab as ThreadSearch['tab']) : undefined,
  }),
  component: ThreadPage,
  errorComponent: RouteError,
})

export interface UsageSearch {
  days?: number
  user?: string
}

const usageRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/usage',
  validateSearch: (s: Record<string, unknown>): UsageSearch => ({
    days: [7, 30, 90].includes(Number(s.days)) ? Number(s.days) : undefined,
    user: typeof s.user === 'string' && s.user ? s.user : undefined,
  }),
  component: UsagePage,
  errorComponent: RouteError,
})

const usersRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/users',
  beforeLoad: ({ context }) => {
    if (!(context as { me?: { admin: boolean } }).me?.admin) throw redirect({ to: '/' })
  },
  component: UsersPage,
  errorComponent: RouteError,
})

const routeTree = rootRoute.addChildren([
  loginRoute,
  appRoute.addChildren([homeRoute, threadsRoute, threadRoute, usageRoute, usersRoute]),
])

export const router = createRouter({
  routeTree,
  context: { queryClient },
  defaultPreload: 'intent',
  scrollRestoration: true,
})

declare module '@tanstack/react-router' {
  interface Register {
    router: typeof router
  }
}

export { threadRoute, threadsRoute, usageRoute, loginRoute }
