import CIFleetKit
import SwiftUI

/// One of More's read lists, under the bar every pushed screen has.
struct MoreListView: View {
    let list: MoreList

    var body: some View {
        Group {
            switch list {
            case .capacity: CapacityList()
            case .prs: PullRequestList()
            case .releases: ReleasesList()
            case .operations: OperationsList()
            case .lane: LaneList()
            case .scheduler: SchedulerList()
            case .failures: FailuresList()
            case .catalog: CatalogList()
            }
        }
        .detailBar(list.title)
    }
}
