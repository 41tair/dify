import { getRouteMetadata } from '@/app/route-metadata'
import Composer from '@/features/workflow-fragments/composer'

export function generateMetadata() {
  return getRouteMetadata('app', ($) => $['newApp.starter.workflowTitle'])
}

export default function NewWorkflowPage() {
  return <Composer />
}
