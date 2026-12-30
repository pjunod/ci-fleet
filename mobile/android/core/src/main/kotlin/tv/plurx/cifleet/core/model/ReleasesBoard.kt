package tv.plurx.cifleet.core.model

import java.util.Calendar
import java.util.GregorianCalendar
import java.util.Locale
import java.util.TimeZone
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.Span

/**
 * What the Releases screens derive from [ReleasesView]: what a build would be, and the words. They
 * are the console's (`ui/page-releases.js`).
 */
object ReleaseWords {
    fun platform(id: String): String = when (id) {
        "ios" -> "iPhone, iPad"
        "tvos" -> "Apple TV"
        "android" -> "Android"
        else -> id
    }

    /** The name beside a tick box. */
    fun platformInSheet(id: String): String = if (id == "ios") "iPhone and iPad" else platform(id)

    fun platforms(ids: List<String>): String = ids.joinToString(", ") { platform(it) }

    /** "All platforms" when a change reaches every one of an app's several. */
    fun reach(app: ReleasesView.App, ids: List<String>): String =
        if (ids.size == app.platforms.size && ids.size > 1) "All platforms" else platforms(ids)

    fun plural(count: Int, word: String): String = "$count $word${if (count == 1) "" else "s"}"

    fun state(platform: ReleasesView.Platform): String = when (platform.state) {
        "waiting" -> "${platform.waiting ?: 0} waiting"
        "current" -> "Up to date"
        "failed" -> "Build failed"
        else -> "Unknown"
    }

    fun failed(platforms: List<String>): String = "${platforms(platforms)} did not go out"

    fun testers(testers: String?): String? = when (testers) {
        "external" -> "Internal and external testers"
        "review" -> "Internal testers; Apple is reviewing it for external testers"
        "approved" -> "Approved by Apple, going to external testers"
        "submitting" -> "Internal testers; being sent to Apple for external testers"
        "not_checked" -> "Uploaded. Apple has not been asked about this build yet."
        "play_internal" -> "Play internal testers"
        else -> null
    }

    /** "today 04:52", "yesterday 21:26", "Dec 3 09:00", in the device's zone. */
    fun moment(epoch: Long?, now: Long, zone: TimeZone = TimeZone.getDefault()): String {
        if (epoch == null) return "–"
        fun day(at: Long): Long {
            val local = GregorianCalendar(zone).apply { timeInMillis = at * 1000 }
            val utc = GregorianCalendar(TimeZone.getTimeZone("UTC")).apply {
                clear()
                set(local.get(Calendar.YEAR), local.get(Calendar.MONTH), local.get(Calendar.DAY_OF_MONTH))
            }
            return utc.timeInMillis / 86_400_000
        }
        val word = when (day(now) - day(epoch)) {
            0L -> "today"
            1L -> "yesterday"
            -1L -> "tomorrow"
            else -> {
                val local = GregorianCalendar(zone).apply { timeInMillis = epoch * 1000 }
                "${local.getDisplayName(Calendar.MONTH, Calendar.SHORT, Locale.US)} ${local.get(Calendar.DAY_OF_MONTH)}"
            }
        }
        return "$word ${Format.clock(epoch, zone = zone)}"
    }
}

/** The signing Mac as the screens say it. */
data class SigningMac(
    val online: Boolean,
    /** The app it is building now. */
    val busy: String?,
    /** "Signing Mac online, free", "Signing Mac silent for 12 min". */
    val words: String,
)

val ReleasesView.signingMac: SigningMac
    get() = when (signing?.state) {
        "online" -> {
            val busy = signing.lane?.firstOrNull { it.state == "running" }?.name
            SigningMac(true, busy, "Signing Mac online, ${busy?.let { "building $it" } ?: "free"}")
        }
        "silent" -> {
            val seen = signing.seenAt
            val since = if (seen != null && generated != null) " for ${Span.text(generated - seen)}" else ""
            SigningMac(false, null, "Signing Mac silent$since")
        }
        else -> SigningMac(false, null, "Signing Mac not connected")
    }

/** Something was uploaded at some time. */
val ReleasesView.App.recorded: Boolean get() = platforms.any { it.build != null }

/** An app with nothing to say: it goes in the line at the end of the list. */
val ReleasesView.App.silent: Boolean
    get() = !recorded && waiting.isNullOrEmpty() && request == null && building == null && failure == null && error.isNullOrEmpty()

/** `0.12.0 (2848)`, or `1.1.9 (27, 26)` where the platforms' builds differ; null without a record. */
val ReleasesView.App.latest: String?
    get() = platforms.filter { it.build != null }
        .groupBy { it.version.orEmpty() }
        .map { (version, rows) -> "$version (${rows.mapNotNull { it.build }.distinct().joinToString(", ")})".trim() }
        .joinToString(" · ")
        .ifEmpty { null }

/** Paused, or asked to be. */
val ReleasesView.Pause?.isHeld: Boolean get() = this?.state == "paused" || this?.state == "pausing"

/** "Automatic builds paused" in the next build's place; null while they run. */
val ReleasesView.App.automaticHeld: String?
    get() = when (pauses?.get("automatic")?.state) {
        "paused" -> "Automatic builds paused"
        "pausing" -> "Pausing automatic builds"
        else -> null
    }

/** What a request or a running job says of itself; null when nothing is going. */
fun ReleasesView.App.progress(now: Long): String? {
    val asked = request
    if (asked != null) {
        return when (asked.state) {
            "queued" -> "Build requested by ${asked.actor ?: "someone"}"
            "running" -> "Building since ${asked.stateAt?.let { Format.clock(it) } ?: "–"}"
            else -> "Run finished, waiting for the upload record"
        }
    }
    val run = building ?: return null
    return "Building since ${Format.clock(run.started ?: run.created ?: now)}"
}

/** Some platform has changes merged and in no build, by the collector's own count. */
val ReleasesView.App.hasWaiting: Boolean get() = platforms.any { (it.waiting ?: 0) > 0 }

/** A build would carry something: changes, or a platform's first upload. */
val ReleasesView.App.hasSomethingToBuild: Boolean get() = plan().platforms.isNotEmpty()

/** Built before, and nobody knows what was merged since. A failed platform can be this too. */
val ReleasesView.Platform.unsure: Boolean
    get() = build != null && (waiting ?: 0) == 0L && (known == false || state == "unknown")

/** Every platform has everything merged, whether or not a repeat of it failed. */
val ReleasesView.App.current: Boolean get() = platforms.all { it.build != null && (it.waiting ?: 0) == 0L && !it.unsure }

/** The sentence at the head of an app's screen. */
fun ReleasesView.App.summary(now: Long): String {
    if (!hasWaiting) {
        return when {
            current -> "Every merged change is in a build."
            recorded -> "Not every platform is known. Last read ${readAt?.let { "${Span.text(now - it)} ago" } ?: "never"}."
            else -> "No upload record yet, so what is waiting is unknown."
        }
    }
    // One change can wait on several platforms: the listed changes count it once, unless the list was cut.
    val count = waitingCount?.toInt() ?: maxOf(waiting.orEmpty().size.toLong(), platforms.maxOf { it.waiting ?: 0 }).toInt()
    val oldest = platforms.mapNotNull { it.oldestAt }.minOrNull()
    return "${ReleaseWords.plural(count, "change")} ${if (count == 1) "is" else "are"} merged but not in any build." +
        (oldest?.let { " The oldest has waited ${Span.text(now - it)}." } ?: "")
}

/** What a build recorded: the line under its number, and whether it repeated the one before. */
data class BuildSaid(val words: String, val unchanged: Boolean = false)

fun ReleasesView.App.said(build: ReleasesView.Build): BuildSaid {
    val inIt = platforms.map { it.id }.filter { it in build.platforms }
    val since = inIt.mapNotNull { build.platforms[it] }.distinct()
    val changes = build.changes.orEmpty()
    val touched = platforms.map { it.id }.filter { id -> build.touched?.contains(id) ?: changes.any { id in it.platforms.orEmpty() } }
    if (since.isEmpty()) return BuildSaid("First build on record here")
    val count = (build.changeCount ?: changes.size.toLong()).toInt()
    if (count == 0) return BuildSaid("No app change since the build before it", unchanged = true)
    val tail = when {
        // Which platforms were left alone is known only when every change is listed.
        (build.touched != null || count == changes.size) && touched.size < inIt.size -> ", ${ReleaseWords.platforms(touched)} only"
        since.size == 1 -> " since ${since[0]}"
        else -> ""
    }
    return BuildSaid(ReleaseWords.plural(count, "change") + tail)
}

/** What a build of this app would be: which platforms, and whether it repeats an unchanged one. */
data class BuildPlan(val platforms: List<ReleasesView.Platform>, val rebuild: Boolean)

/** @param only the platforms asked for (a retry, "Build anyway"); null takes what has something to build. */
fun ReleasesView.App.plan(only: List<String>? = null): BuildPlan {
    val chosen = platforms.filter { if (only != null) it.id in only else (it.waiting ?: 0) > 0 || it.build == null }
    return BuildPlan(chosen, chosen.any { it.build != null && (it.waiting ?: 0) == 0L })
}

/** "4 changes since 2841", beside a platform's tick box. */
val ReleasesView.Platform.since: String
    get() {
        val count = (waiting ?: 0).toInt()
        return when {
            build == null -> "First recorded build"
            count > 0 -> "${ReleaseWords.plural(count, "change")} since $build"
            unsure -> "Not known since $build"
            else -> "No change since $build"
        }
    }

/** What the review sheet says of a build of the ticked platforms. */
data class BuildReview(
    val ids: List<String>,
    val rebuild: Boolean,
    /** The signing Mac is not reporting: the request waits for it. */
    val wait: Boolean,
    val explanation: String,
    val from: String,
    val goesTo: String,
    val waiting: String,
    /** Why it cannot be sent; null when it can. */
    val blocked: String?,
    val confirm: String,
)

fun ReleasesView.review(app: ReleasesView.App, ids: List<String>): BuildReview {
    val (chosen, rebuild) = app.plan(ids)
    val mac = signingMac
    val silent = !mac.online
    val external = app.pauses?.get("external")
    val apple = chosen.any { it.id != "android" }
    val play = chosen.any { it.id == "android" }
    val goes = listOfNotNull("TestFlight".takeIf { apple }, "Play internal testers".takeIf { play }).joinToString(" and ") +
        when {
            !apple || external == null -> ""
            external.isHeld -> "; sending to external testers is paused"
            else -> ", then external TestFlight testers automatically"
        }
    return BuildReview(
        ids = chosen.map { it.id },
        rebuild = rebuild,
        wait = silent,
        explanation = when {
            chosen.any { it.unsure } -> "It is not known whether anything has changed, so a new build may be identical." +
                if (app.canRebuild == true) " To build without knowing, give a reason." else ""
            rebuild -> "A new build would be identical. Testers would be told to update for nothing. To replace a broken build, give a reason."
            silent -> "Your request can wait for the signing Mac. If it is not back within 2 hours, the request expires and nothing is built."
            else -> ""
        },
        from = "main at ${(app.main?.sha ?: app.head)?.take(10) ?: "its newest commit"}",
        goesTo = goes.ifEmpty { "–" },
        waiting = when {
            silent -> mac.words
            mac.busy != null -> "The signing Mac is building ${mac.busy}. Yours starts after it."
            else -> "The signing Mac is free. Starts within a minute."
        },
        blocked = when {
            app.main?.state == "failure" -> "Tests on main are failing: ${app.main.failing.orEmpty().take(3).joinToString(", ")}."
            rebuild && app.canRebuild != true -> "${app.name} cannot be rebuilt unchanged."
            chosen.isEmpty() -> "Choose a platform."
            else -> null
        },
        confirm = when {
            silent -> "Wait for it"
            rebuild -> "Build anyway"
            else -> "Build ${ReleaseWords.plural(chosen.size, "platform")}"
        },
    )
}
