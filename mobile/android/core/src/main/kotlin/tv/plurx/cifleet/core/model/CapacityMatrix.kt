package tv.plurx.cifleet.core.model

/**
 * The Capacity screen's host matrix (png/IPadCapacity.png): one row per lane, one column per host,
 * each cell what that host offers the lane and how much of it is busy.
 *
 * It is a reading of the snapshot's pools and runners with the scaler's status for the cloud
 * column. A cell is one eligible host, not extra capacity: the same runner counts in every lane
 * whose labels it carries.
 */
data class CapacityMatrix(
    val columns: List<Column>,
    val rows: List<Row>,
) {
    /** What a cell's mark says, in the order the worse reading wins. */
    enum class CellState {
        /** The host's agent is silent: what its runners are doing is not known. */
        notObserved,
        drainRequested,
        drained,
        offline,
        busy,
        idle;

        val raw: String get() = name
    }

    data class Cell(val busy: Long, val slots: Long, val state: CellState) {
        /** "1/2", and "?" where the host is not observed. */
        val text: String get() = if (state == CellState.notObserved) "?" else "$busy/$slots"
    }

    data class Column(
        /** The host's collector name. */
        val id: String,
        val title: String,
        val cloud: Boolean,
    )

    /** How many physical hosts stand behind a lane, as `/api/capacity` knows them. */
    sealed interface Independence {
        /** Every known host has a qualified runner online. */
        data class All(val count: Long) : Independence

        /** Fewer online than known: "0 of 1". */
        data class Partly(val online: Long, val known: Long) : Independence

        /** Known, but the observation is not current. */
        data class Stale(val count: Long) : Independence

        /** The collector cannot name the hosts behind the lane's registrations. */
        data object Unknown : Independence
    }

    data class Row(
        /** The pool's name: "ci-nonvoter-store". */
        val id: String,
        val pool: Snapshot.Pool,
        /** By column ID; a host that offers the lane nothing has no cell. */
        val cells: Map<String, Cell>,
        val independence: Independence?,
    )

    companion object {
        /** @param agentStale seconds after which a silent agent's host is not observed (the collector's 60). */
        operator fun invoke(
            snapshot: Snapshot,
            overflow: OverflowStatus?,
            capacity: CapacityView?,
            agentStale: Long = 60,
        ): CapacityMatrix {
            // Hosts by name, the scaler's last.
            val hosts = snapshot.hosts.sortedWith(compareBy({ if (it.cloud == true) 1 else 0 }, { it.name }))
            val columns = hosts.map {
                Column(it.name, if (it.cloud == true) it.name.uppercase() else it.name, it.cloud == true)
            }
            val runners = LinkedHashMap<String, Snapshot.Runner>()
            for (runner in snapshot.runners) runners.putIfAbsent(runner.name, runner)
            // The lanes with the most runners first, then by name: an order that does not move as jobs come and go.
            val pools = snapshot.pools.sortedWith(compareBy({ -(it.registered ?: 0L) }, { it.name }))
            val rows = pools.map { pool ->
                val lane = (pool.labels ?: emptyList()).toSet() - "self-hosted"
                val cells = LinkedHashMap<String, Cell>()
                for (host in hosts) {
                    if (host.cloud == true) {
                        cloud(lane, overflow)?.let { cells[host.name] = it }
                        continue
                    }
                    val here = (pool.runners ?: emptyList()).mapNotNull { runners[it] }
                        .filter { it.alias == (host.alias ?: host.name) }
                    if (here.isEmpty()) continue
                    val observed = host.agentAge?.let { it <= agentStale } ?: false
                    val state = when {
                        !observed -> CellState.notObserved
                        here.any { it.draining == true } -> CellState.drainRequested
                        here.any { it.paused == true } -> CellState.drained
                        here.any { it.online != true } -> CellState.offline
                        here.any { (it.busy ?: 0L) > 0 } -> CellState.busy
                        else -> CellState.idle
                    }
                    cells[host.name] = Cell(
                        busy = here.sumOf { it.busy ?: 0L },
                        slots = here.sumOf { it.capacity ?: 1L },
                        state = state,
                    )
                }
                val item = capacity?.items?.firstOrNull { (it.labels ?: emptyList()).toSet() - "self-hosted" == lane }
                Row(pool.name, pool, cells, item?.let(::independence))
            }
            return CapacityMatrix(columns, rows)
        }

        /** The scaler's VMs for the lanes its pools carry: busy VMs of the most it may run. */
        private fun cloud(lane: Set<String>, overflow: OverflowStatus?): Cell? {
            if (overflow == null || overflow.live != true) return null
            val pools = (overflow.pools ?: emptyList()).filter { pool -> (pool.labels ?: emptyList()).any { it in lane } }
            if (pools.isEmpty()) return null
            val names = pools.map { it.name }.toSet()
            val busy = (overflow.vms ?: emptyList()).count { (it.pool ?: "") in names && it.state == "busy" }.toLong()
            return Cell(busy, pools.mapNotNull { it.maxVMs }.sum(), if (busy > 0) CellState.busy else CellState.idle)
        }

        private fun independence(item: CapacityView.Item): Independence {
            val known = item.knownPhysicalHosts
            if (known == null || known <= 0) return Independence.Unknown
            if (item.current == false) return Independence.Stale(known)
            val online = item.qualifiedOnlinePhysicalHosts ?: 0L
            return if (online >= known) Independence.All(known) else Independence.Partly(online, known)
        }
    }
}

/** One host's last 24 hours of slot use, oldest first, for the bars under the matrix. */
data class Utilisation(
    /** 24 shares of the host's slots that were busy, 0...1; null where nothing was sampled or the host offered no slot that hour. */
    val hours: List<Double?>,
    /** Hours in which every slot was busy for every sampled minute. */
    val full: List<Boolean>,
    /** The first hour's start. */
    val from: Long,
) {
    val hoursAtCapacity: Int get() = full.count { it }
}

/** @param now the collector's clock; the last bar is the hour it is in. */
fun CapacityView.utilisation(host: String, now: Long): Utilisation? {
    val samples = hostHours?.get(host) ?: return null
    val last = now - now % 3600
    val from = last - 23 * 3600
    val hours = MutableList<Double?>(24) { null }
    val full = MutableList(24) { false }
    for (sample in samples) {
        val offset = sample.hour - from
        val index = offset / 3600
        if (offset % 3600 != 0L || index < 0 || index >= 24) continue
        hours[index.toInt()] = sample.busy
        full[index.toInt()] = (sample.sampledMinutes ?: 0L) > 0 && sample.fullMinutes == sample.sampledMinutes
    }
    return Utilisation(hours, full, from)
}
