package tv.plurx.cifleet.more

import androidx.compose.runtime.Composable
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.more.lists.CapacityList
import tv.plurx.cifleet.shell.LocalWide
import tv.plurx.cifleet.more.lists.CatalogList
import tv.plurx.cifleet.more.lists.FailuresList
import tv.plurx.cifleet.more.lists.LaneList
import tv.plurx.cifleet.more.lists.OperationsList
import tv.plurx.cifleet.releases.ReleasesList
import tv.plurx.cifleet.more.lists.SchedulerList

/** One of More's read lists, under the bar every pushed screen has (each list's frame draws it). */
@Composable
fun MoreListScreen(list: MoreList) {
    when (list) {
        MoreList.capacity -> if (LocalWide.current) CapacityTabletScreen() else CapacityList()
        MoreList.prs -> PullRequestList()
        MoreList.releases -> ReleasesList()
        MoreList.operations -> OperationsList()
        MoreList.lane -> LaneList()
        MoreList.scheduler -> SchedulerList()
        MoreList.failures -> FailuresList()
        MoreList.catalog -> CatalogList()
    }
}
