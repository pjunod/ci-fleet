package tv.plurx.cifleet.core.state

import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.serialization.KSerializer
import kotlinx.serialization.serializer
import tv.plurx.cifleet.core.model.AccessView
import tv.plurx.cifleet.core.model.ActionDetail
import tv.plurx.cifleet.core.model.ActionsPage
import tv.plurx.cifleet.core.model.RecoveryResources
import tv.plurx.cifleet.core.model.ActivityView
import tv.plurx.cifleet.core.model.CapacityView
import tv.plurx.cifleet.core.model.DeviceList
import tv.plurx.cifleet.core.model.CatalogView
import tv.plurx.cifleet.core.model.FailuresView
import tv.plurx.cifleet.core.model.FinishedPage
import tv.plurx.cifleet.core.model.LaneView
import tv.plurx.cifleet.core.model.OverflowStatus
import tv.plurx.cifleet.core.model.RecoveryPlan
import tv.plurx.cifleet.core.model.ReleasesView
import tv.plurx.cifleet.core.model.SupervisorView
import tv.plurx.cifleet.core.model.RequestDetail
import tv.plurx.cifleet.core.model.SchedulerView
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.Brief
import tv.plurx.cifleet.core.model.ClaimsView
import tv.plurx.cifleet.core.model.ControllerInbox
import tv.plurx.cifleet.core.model.ControllerView
import tv.plurx.cifleet.core.model.IncidentDetail
import tv.plurx.cifleet.core.model.JournalPage
import tv.plurx.cifleet.core.model.OperationsView
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.net.CollectorClient

/**
 * Every read the screens make from one collector, each kept as a [Feed].
 *
 * A feed is polled only while a visible screen watches it; the attention view is always watched,
 * because the tab counts and every screen's "is this current" line come from it. Detail reads
 * (one incident, one action's journal) are feeds too, made on first use and kept, so going back to
 * a screen shows what was last read at once.
 */
class Fleet(
    val client: CollectorClient,
    actor: String? = null,
    private val clock: () -> Long = System::currentTimeMillis,
) {
    val attention: Feed<Attention> =
        Feed(name = "what needs you", clock = clock, isFresh = { it.fresh ?: false }) { client.attention(actor) }
    private val feeds = mutableMapOf<String, PolledFeed>()

    init {
        attention.watchers.set(1)
    }

    val snapshot: Feed<Snapshot> get() = feed("/api/snapshot", name = "the fleet snapshot", isFresh = { it.fresh ?: false })
    val brief: Feed<Brief> get() = feed("/api/brief", name = "host room")
    val claims: Feed<ClaimsView> get() = feed("/api/claims", name = "claims")
    val intents: Feed<ClaimsView> get() = feed("/api/intents", name = "change intents")
    val controller: Feed<ControllerView> get() = feed("/api/controller", name = "the controller role")
    val inbox: Feed<ControllerInbox> get() = feed("/api/controller/inbox", name = "the controller inbox")
    val operations: Feed<OperationsView> get() = feed("/api/operations", name = "Operations")
    val actions: Feed<ActionsPage> get() = feed("/api/actions", name = "recent actions")
    val journalEvents: Feed<JournalPage> get() = feed("/api/journal", name = "the journal")
    val recoveries: Feed<RecoveryResources> get() = feed("/api/recovery/resources", name = "guarded recoveries")

    val access: Feed<AccessView> get() = feed("/api/access", name = "access")
    val activity: Feed<ActivityView> get() = feed("/api/activity", name = "activity")
    val capacity: Feed<CapacityView> get() = feed("/api/capacity", name = "capacity")
    val overflow: Feed<OverflowStatus> get() = feed("/api/overflow", name = "the overflow status")
    val supervisor: Feed<SupervisorView> get() = feed("/api/supervisor", name = "the recovery policy")
    val releases: Feed<ReleasesView> get() = feed("/api/releases", name = "releases")
    val lane: Feed<LaneView> get() = feed("/api/lane", name = "the lane")
    val scheduler: Feed<SchedulerView> get() = feed("/api/scheduler", name = "the scheduler")
    val failures: Feed<FailuresView> get() = feed("/api/failures", name = "failures")
    val catalog: Feed<CatalogView> get() = feed("/api/catalog", name = "the catalog")
    val devices: Feed<DeviceList> get() = feed("/api/devices", name = "push devices")
    val finished: Feed<FinishedPage> get() = feed("/api/finished", name = "finished jobs")

    fun recoveryPlan(resourceID: String): Feed<RecoveryPlan> =
        feed("/api/recovery/plan", query = listOf("resource_id" to resourceID), name = "the recovery plan")

    fun request(id: String): Feed<RequestDetail> = feed("/api/requests/$id", name = "the request")

    fun incident(id: String): Feed<IncidentDetail> = feed("/api/incidents/$id", name = "the incident")

    fun action(id: String): Feed<ActionDetail> = feed("/api/actions/$id", name = "the action")

    fun journal(action: String): Feed<JournalPage> =
        feed("/api/journal", query = listOf("action_id" to action), name = "the action journal")

    /** The feed for one route, made on first use. The same path always gives the same feed. */
    inline fun <reified Value : Any> feed(
        path: String,
        query: List<Pair<String, String>> = emptyList(),
        name: String,
        noinline isFresh: (Value) -> Boolean = { true },
    ): Feed<Value> = feed(path, query, name, serializer<Value>(), isFresh)

    @Suppress("UNCHECKED_CAST")
    fun <Value : Any> feed(
        path: String,
        query: List<Pair<String, String>>,
        name: String,
        serializer: KSerializer<Value>,
        isFresh: (Value) -> Boolean = { true },
    ): Feed<Value> = synchronized(feeds) {
        val key = path + "?" + query.joinToString("&") { "${it.first}=${it.second}" } + "#" + serializer.descriptor.serialName
        feeds.getOrPut(key) {
            Feed(name = name, clock = clock, isFresh = isFresh) { client.read(path, query, serializer) }
        } as Feed<Value>
    }

    /** One poll: every feed a visible screen watches, at once. */
    suspend fun refreshWatched() {
        val watched = synchronized(feeds) { listOf<PolledFeed>(attention) + feeds.values.filter { it.watchers.get() > 0 } }
        coroutineScope { watched.map { async { it.refresh() } }.awaitAll() }
    }
}
