package tv.plurx.cifleet.core.nav

import tv.plurx.cifleet.core.model.Attention

/** The five destinations, in the renderings' order. */
enum class Destination(val raw: String, val title: String) {
    now("now", "Now"),
    fleet("fleet", "Fleet"),
    jobs("jobs", "Jobs"),
    coordination("coordination", "Coordination"),
    more("more", "More");

    companion object {
        fun fromRaw(raw: String): Destination? = entries.firstOrNull { it.raw == raw }
    }
}

/** A screen pushed onto a destination's stack. */
sealed interface Route {
    /** A host, by its collector name. */
    data class Host(val name: String) : Route

    /** A waiting job: why it waits. */
    data class Job(val id: Long) : Route
    data class Incident(val id: String) : Route

    /** One control as it stands: its state, what is known, how to undo it. */
    data class Action(val id: String) : Route

    /** One control's full journal. */
    data class Journal(val id: String) : Route

    /** A request waiting for a decision, with its conflicts. */
    data class Request(val id: String) : Route

    /** One app's test builds, by its id. */
    data class Release(val app: String) : Route

    /** One of More's lists. */
    data class List(val list: MoreList) : Route

    /** More → Notifications: this device's push, and whether push is delivering. */
    data object Notifications : Route

    /** More → Devices: every device registered for push. */
    data object Devices : Route
}

/** The read lists under More. */
enum class MoreList(val raw: String, val title: String) {
    capacity("capacity", "Capacity"),
    prs("prs", "Pull requests"),
    releases("releases", "Releases"),
    operations("operations", "Operations"),
    lane("lane", "Lane"),
    scheduler("scheduler", "Scheduler"),
    failures("failures", "Failures"),
    catalog("catalog", "Catalog");

    companion object {
        fun fromRaw(raw: String): MoreList? = entries.firstOrNull { it.raw == raw }
    }
}

/**
 * Where a link lands: a destination, the screens pushed on it, and the segment its root shows.
 *
 * The text form is a path, `fleet/host/host2`, `now/incident/<id>`, `now/action/<id>`, `jobs/job/81`,
 * `coordination/request/<id>`, `more/capacity`, `more/releases/release/<app>`, `more/notifications`, with an optional `#segment` for the root
 * (`jobs#running`). Behind the app's scheme (`cifleet://now/action/<id>`) it is the link a notification
 * and another app open. A notification's target (`/api/attention` `items[].target`) maps to the same value,
 * so a tap, a push and a launch argument all open a screen one way. A link that does not parse opens
 * nothing.
 *
 * A link comes from outside the app (another app, a notification's payload), and what it names is
 * then asked of the collector by path (`/api/actions/<id>`). So an id in a link is letters, digits,
 * `.`, `_` and `-` only and never holds `..` ([isID]): nothing in it can add a path segment, a query
 * or an escape, and a link that carries anything else opens nothing.
 */
data class Deeplink(val destination: Destination, val path: List<Route> = emptyList(), val segment: String? = null) {
    companion object {
        fun parse(text: String): Deeplink? {
            val halves = text.split("#", limit = 2)
            val parts = ArrayDeque(halves[0].split("/").filter { it.isNotEmpty() })
            val destination = parts.removeFirstOrNull()?.let(Destination::fromRaw) ?: return null
            val path = mutableListOf<Route>()
            while (parts.isNotEmpty()) {
                val word = parts.removeFirst()
                if (destination == Destination.more && path.isEmpty()) {
                    val list = MoreList.fromRaw(word)
                    if (list != null) {
                        path.add(Route.List(list))
                        continue
                    }
                    if (word == "notifications" || word == "devices") {
                        path.add(if (word == "devices") Route.Devices else Route.Notifications)
                        continue
                    }
                }
                val value = parts.removeFirstOrNull()?.takeIf(::isID) ?: return null
                path.add(
                    when (word) {
                        "host" -> Route.Host(value)
                        "incident" -> Route.Incident(value)
                        "action" -> Route.Action(value)
                        "journal" -> Route.Journal(value)
                        "request" -> Route.Request(value)
                        "release" -> Route.Release(value)
                        "job" -> Route.Job(value.toLongOrNull() ?: return null)
                        else -> return null
                    },
                )
            }
            return Deeplink(destination, path, halves.getOrNull(1)?.takeIf { it.isNotEmpty() })
        }

        /**
         * Where an attention item's chevron leads, pushed on the destination it was tapped in.
         * A request is decided in Coordination, on its own screen, where its conflicts are shown live.
         */
        fun of(target: Attention.Target, from: Destination): Deeplink? = if (!isID(target.id)) null else when (target.route) {
            "incident" -> Deeplink(from, listOf(Route.Incident(target.id)))
            "request" -> Deeplink(Destination.coordination, listOf(Route.Request(target.id)))
            "action" -> Deeplink(from, listOf(Route.Action(target.id)))
            "host" -> Deeplink(from, listOf(Route.Host(target.id)))
            "notifications" -> Deeplink(Destination.more, listOf(Route.Notifications))
            else -> null
        }

        /**
         * A push target (`route`/`route_id` of an FCM message, `items[].push.target` and `.why`) as a
         * place in the app. An incident and an action open over Now, a request in Coordination, a
         * waiting job over Jobs.
         */
        fun ofPush(target: Attention.Target): Deeplink? = when (target.route) {
            "job" -> target.id.toLongOrNull()?.let { Deeplink(Destination.jobs, listOf(Route.Job(it))) }
            else -> of(target, Destination.now)
        }

        /** Whether a link may carry this id: 1 to 128 letters, digits, `.`, `_` or `-`, without `..`. */
        fun isID(value: String): Boolean = value.length in 1..128 && !value.contains("..") &&
            value.all { it in 'A'..'Z' || it in 'a'..'z' || it in '0'..'9' || it == '.' || it == '_' || it == '-' }

        /** The app's scheme: `cifleet://now/action/<id>` is the text form `now/action/<id>` behind it. */
        const val SCHEME = "cifleet"

        /** A link as another app or a notification hands it over; null for any other scheme or an unknown place. */
        fun parseUrl(url: String): Deeplink? {
            val prefix = "$SCHEME://"
            return if (url.startsWith(prefix, ignoreCase = true)) parse(url.substring(prefix.length)) else null
        }
    }
}

/** The text form (`now/action/<id>`), which [Deeplink.parse] reads back. */
val Deeplink.text: String
    get() {
        val parts = path.map { route ->
            when (route) {
                is Route.Host -> "host/${route.name}"
                is Route.Job -> "job/${route.id}"
                is Route.Incident -> "incident/${route.id}"
                is Route.Action -> "action/${route.id}"
                is Route.Journal -> "journal/${route.id}"
                is Route.Request -> "request/${route.id}"
                is Route.Release -> "release/${route.app}"
                is Route.List -> route.list.raw
                Route.Notifications -> "notifications"
                Route.Devices -> "devices"
            }
        }
        return (listOf(destination.raw) + parts).joinToString("/") + (segment?.let { "#$it" } ?: "")
    }

/** The link behind the app's scheme. */
val Deeplink.url: String get() = "${Deeplink.SCHEME}://$text"

/**
 * A place a tablet names beside the five destinations: a destination, or one of More's lists
 * (the iPad's sidebar; here the rail's Ops and the list behind its menu). A place is not a second
 * kind of navigation: each opens the same route a phone pushes, and whatever is pushed on it
 * belongs to it.
 */
enum class Place(val raw: String) {
    now("now"),
    fleet("fleet"),
    capacity("capacity"),
    jobs("jobs"),
    prs("prs"),
    releases("releases"),
    operations("operations"),
    coordination("coordination"),
    lane("lane"),
    scheduler("scheduler"),
    failures("failures"),
    catalog("catalog");

    val id: String get() = raw

    /** The destination the place lives under. */
    val destination: Destination
        get() = when (this) {
            now -> Destination.now
            fleet -> Destination.fleet
            jobs -> Destination.jobs
            coordination -> Destination.coordination
            else -> Destination.more
        }

    /** The list under More this place shows; null for a destination of its own. */
    val list: MoreList?
        get() = when (this) {
            capacity -> MoreList.capacity
            prs -> MoreList.prs
            releases -> MoreList.releases
            operations -> MoreList.operations
            lane -> MoreList.lane
            scheduler -> MoreList.scheduler
            failures -> MoreList.failures
            catalog -> MoreList.catalog
            else -> null
        }

    val title: String
        get() = when (this) {
            prs -> "PRs"
            catalog -> "Catalog and policy"
            else -> list?.title ?: destination.title
        }

    /** Where the place opens. */
    val link: Deeplink
        get() = Deeplink(destination, list?.let { listOf(Route.List(it)) } ?: emptyList())

    /** What the sidebar counts beside the place: things waiting for a person, from `/api/attention`. */
    fun count(counts: Attention.Counts?): Long? = when (this) {
        now -> counts?.attention
        jobs -> counts?.jobsWaiting
        operations -> counts?.incidents
        coordination -> counts?.requests
        else -> null
    }

    companion object {
        /** The entries above the "More" heading. */
        val primary: List<Place> = listOf(now, fleet, capacity, jobs, prs, releases, operations, coordination)
        val more: List<Place> = listOf(lane, scheduler, failures, catalog)

        /**
         * The place a destination and what is pushed on it belong to; null for More's own root
         * (the collector's address and the account), which the sidebar's foot opens.
         */
        fun of(destination: Destination, path: List<Route>): Place? = when (destination) {
            Destination.now -> now
            Destination.fleet -> fleet
            Destination.jobs -> jobs
            Destination.coordination -> coordination
            Destination.more -> {
                val list = (path.firstOrNull() as? Route.List)?.list
                if (list == null) null else entries.firstOrNull { it.list == list }
            }
        }
    }
}
