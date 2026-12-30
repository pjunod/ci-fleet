package tv.plurx.cifleet.push

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import tv.plurx.cifleet.MainActivity
import tv.plurx.cifleet.R
import tv.plurx.cifleet.core.device.DeviceStore
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.text
import tv.plurx.cifleet.core.push.ActionActivity
import tv.plurx.cifleet.core.push.Interruption
import tv.plurx.cifleet.core.push.PushAction
import tv.plurx.cifleet.core.push.PushAlert
import tv.plurx.cifleet.core.push.PushCategory
import tv.plurx.cifleet.core.push.PushContent
import tv.plurx.cifleet.core.push.actionLink

/**
 * The one place a parsed message becomes a notification, so a recorded payload can be handed to it
 * directly and show what the notifier's would.
 *
 * **Nothing here can act on the fleet.** A notification and its buttons only open the app at a screen
 * (`MainActivity`'s `route`); a decision is then made there, through the confirm sheet and the
 * device's biometrics, like any other.
 *
 * One notification per attention id: the id is the tag, so an update, or a passive "Cleared: …",
 * replaces it. The ongoing notification of an action in flight has a tag of its own, and is shown
 * only for an action this device follows (`PushContent.Activity.step`).
 */
object Notifications {
    private const val INCIDENT = "cifleet.incident"
    private const val REQUEST = "cifleet.request"
    private const val ACTION = "cifleet.action"
    private const val NOTICE = "cifleet.notice"
    private const val IN_FLIGHT = "cifleet.in_flight"
    private const val ALERT_ID = 1
    private const val ONGOING_ID = 2

    private fun channels(context: Context) {
        val manager = context.getSystemService(NotificationManager::class.java)
        manager.createNotificationChannels(
            listOf(
                // One channel per category the notifier names (the iOS categories), so each can be
                // quietened on its own in the system's settings. An incident may hold jobs: it interrupts.
                NotificationChannel(INCIDENT, "Incidents", NotificationManager.IMPORTANCE_HIGH).apply {
                    description = "A pool with no runner online, an agent that stopped reporting: what needs a person."
                },
                NotificationChannel(REQUEST, "Requests", NotificationManager.IMPORTANCE_DEFAULT).apply {
                    description = "A request waiting for a person's decision. It is decided in the app, never from here."
                },
                NotificationChannel(ACTION, "Actions you follow", NotificationManager.IMPORTANCE_DEFAULT).apply {
                    description = "An action you asked to be told about reached its end."
                },
                NotificationChannel(NOTICE, "Notices", NotificationManager.IMPORTANCE_LOW).apply {
                    description = "Something cleared, or push itself needs a look."
                },
                NotificationChannel(IN_FLIGHT, "Actions in flight", NotificationManager.IMPORTANCE_LOW).apply {
                    description = "One ongoing notification while an action you asked to follow is not yet confirmed."
                },
            ),
        )
    }

    /** Whether the person has let this app post notifications. */
    fun allowed(context: Context): Boolean = NotificationManagerCompat.from(context).areNotificationsEnabled()

    /**
     * Shows what an FCM message's `data` asks for. Returns whether it was a message this app shows:
     * one it cannot read, or that it may not post, leaves the notification shade as it was.
     */
    suspend fun present(context: Context, data: Map<String, String>): Boolean {
        val content = PushContent.parse(data) ?: return false
        return when (content) {
            is PushContent.Alert -> alert(context, content.alert)
            is PushContent.Activity -> {
                val store = DeviceStore(context)
                when (content.step(store.watchedHere())) {
                    PushContent.Activity.Step.end -> {
                        endOngoing(context, content.actionID)
                        true
                    }
                    // The collector's instants, moved to this device's clock as last measured.
                    PushContent.Activity.Step.show -> ongoing(context, content.actionID, content.activity.shifted(store.clockOffset()))
                    PushContent.Activity.Step.ignore -> false
                }
            }
        }
    }

    private fun open(context: Context, link: Deeplink, tag: String, kind: String): PendingIntent {
        val intent = Intent(context, MainActivity::class.java)
            .putExtra("route", link.text)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
        // Intents are told apart by their action and data and not their extras, so each is its own request.
        return PendingIntent.getActivity(
            context, "$tag/$kind/${link.text}".hashCode(), intent, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
    }

    @SuppressLint("MissingPermission")
    private fun alert(context: Context, alert: PushAlert): Boolean {
        if (!allowed(context)) return false
        channels(context)
        val channel = when (alert.category) {
            PushCategory.incident, PushCategory.incidentWaiting -> INCIDENT
            PushCategory.request -> REQUEST
            PushCategory.action -> ACTION
            PushCategory.notice -> NOTICE
        }
        val builder = NotificationCompat.Builder(context, channel)
            .setSmallIcon(R.drawable.ic_stat_fleet)
            .setContentTitle(alert.title)
            .setContentText(alert.body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(alert.body))
            .setCategory(NotificationCompat.CATEGORY_STATUS)
            .setAutoCancel(true)
            .setContentIntent(open(context, alert.link(), alert.id, "open"))
            // A cleared item replaces what was shown without a sound or a pop-up.
            .setSilent(alert.isSilent)
            .setPriority(
                when (alert.interruption) {
                    Interruption.timeSensitive -> NotificationCompat.PRIORITY_HIGH
                    Interruption.normal -> NotificationCompat.PRIORITY_DEFAULT
                    Interruption.passive -> NotificationCompat.PRIORITY_LOW
                },
            )
        for (button in alert.category.actions) {
            // Both buttons only open a screen: "Open …" the item, "Why waiting" the job that has waited longest.
            val why = button is PushAction.Why
            builder.addAction(R.drawable.ic_stat_fleet, button.title, open(context, alert.link(why), alert.id, if (why) "why" else "open"))
        }
        NotificationManagerCompat.from(context).notify(alert.id, ALERT_ID, builder.build())
        return true
    }

    /**
     * The ongoing notification of one action in flight (the Live Activity's counterpart on iOS): its
     * title and state as the collector words them, and the job a drain waits for against its usual
     * time. It cannot be swiped away while the action is in flight, and a tap opens the action.
     *
     * `activity` is already on this device's clock ([ActionActivity.shifted]).
     */
    @SuppressLint("MissingPermission")
    fun ongoing(context: Context, actionID: String, activity: ActionActivity): Boolean {
        if (!allowed(context)) return false
        channels(context)
        val now = System.currentTimeMillis() / 1000
        val progress = activity.progress(now)
        val builder = NotificationCompat.Builder(context, IN_FLIGHT)
            .setSmallIcon(R.drawable.ic_stat_fleet)
            .setContentTitle(activity.title)
            .setContentText(activity.state)
            .setSubText(activity.jobLine(now))
            .setCategory(NotificationCompat.CATEGORY_PROGRESS)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setSilent(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setContentIntent(open(context, actionLink(actionID), "activity-$actionID", "open"))
        activity.requestedAt?.let { builder.setWhen(it * 1000).setShowWhen(true).setUsesChronometer(true) }
        if (progress != null) {
            builder.setProgress(100, (progress * 100).toInt(), false)
            builder.setShortCriticalText("${(progress * 100).toInt()}%")
        }
        // Android 16 may promote it to a Live Update, in the status bar and on the lock screen.
        builder.setRequestPromotedOngoing(true)
        val notification: Notification = builder.build()
        NotificationManagerCompat.from(context).notify("activity-$actionID", ONGOING_ID, notification)
        return true
    }

    /** Takes the ongoing notification of an action away: it ended, or it is no longer followed. */
    fun endOngoing(context: Context, actionID: String) {
        NotificationManagerCompat.from(context).cancel("activity-$actionID", ONGOING_ID)
    }
}
