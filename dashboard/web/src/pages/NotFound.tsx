import { Link } from '@tanstack/react-router'
import { Compass } from 'lucide-react'
import { EmptyState, Page } from '../components/ui'

export function NotFound() {
  return (
    <Page title="Not found">
      <div className="rounded-xl bg-surface shadow-card">
        <EmptyState icon={<Compass size={22} />} title="This page doesn't exist">
          The thread may have closed or the link is out of date.{' '}
          <Link to="/" className="text-accent-strong hover:underline">
            Go home
          </Link>
        </EmptyState>
      </div>
    </Page>
  )
}
