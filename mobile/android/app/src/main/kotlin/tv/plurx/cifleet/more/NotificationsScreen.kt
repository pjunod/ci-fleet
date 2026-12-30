package tv.plurx.cifleet.more

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.control.Account
import tv.plurx.cifleet.core.control.VaultError
import tv.plurx.cifleet.core.model.DeviceList
import tv.plurx.cifleet.core.model.PushDevice
import tv.plurx.cifleet.core.model.PushHealth
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.net.CollectorError
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.CodeText
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.FactRow
import tv.plurx.cifleet.theme.FleetButton
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.NavigationRow
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.PlainRow
import tv.plurx.cifleet.theme.RowFrame
import tv.plurx.cifleet.theme.RowMark
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type

/**
 * More → Notifications: what this device is set up for, whether push is delivering, and what is sent.
 * Nothing here is a switch that hides a feature: each line says what is in place and, where something
 * is missing, what it is.
 */
@Composable
fun NotificationsScreen() {
    val app = LocalApp.current
    val push = app.push
    val scope = rememberCoroutineScope()
    var message by remember { mutableStateOf<String?>(null) }
    var failed by remember { mutableStateOf(false) }
    var working by remember { mutableStateOf(false) }
    // The person can change the grant in Settings and come back.
    LaunchedEffect(Unit) { push.refreshPermission() }
    ScreenFrame(
        bar = { _, _ -> FleetBar("Notifications", back = true) },
        needs = { listOf(it.devices) },
    ) { fleet, clock ->
        val account = app.session?.account
        SectionHeading("This device", if (push.registered) "registered" else "not registered", top = 8.dp)
        Fact("Permission", if (push.allowed) "Allowed" else "Not allowed", ok = push.allowed)
        Fact(
            "Push service",
            when {
                !push.configured -> "No Firebase project"
                push.pushToken != null -> "Token received"
                else -> push.pushFailure ?: "No token yet"
            },
            ok = push.pushToken != null,
        )
        Fact(
            "Collector",
            when {
                push.registered -> "Registered" + (account?.who?.let { " as ${it.login}" } ?: "")
                // The forge stopped confirming the token that registered it, or rejected it.
                push.lapsed && account?.who == null -> "Registration lapsed. Sign in again, then turn notifications on."
                push.lapsed -> "Registration lapsed. Turn notifications on to register this device again."
                account?.who == null -> "Not registered. Sign in, then turn notifications on."
                else -> "Not registered"
            },
            ok = push.registered,
        )
        if (!push.registered && account?.who == null) {
            FleetButton("Sign in", { app.navigator.open(Deeplink(Destination.more)) }, Modifier.padding(horizontal = 8.dp).testTag("notifications.signin"), ButtonKind.text)
        }
        if (!push.configured) {
            // What is missing, said once. Everything else in the app works without it.
            Text(
                "This build has no Firebase project, so the push service cannot give this device a token: " +
                    "put the project's google-services.json in app/ and build again.",
                Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 10.dp).testTag("notifications.advisory"),
                style = Type.detail, color = Palette.orangeText,
            )
            Hairline()
        }
        message?.let {
            Text(
                it, Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 10.dp), style = Type.detail,
                color = if (failed) Palette.orangeText else Palette.secondary,
            )
            Hairline()
        }
        FleetButton(
            if (working) "Working" else if (push.registered) "Stop notifications on this device" else "Turn on notifications",
            {
                working = true
                scope.launch {
                    val stopped = if (push.registered) push.disable() else push.enable()
                    failed = stopped != null
                    message = stopped ?: if (push.registered) {
                        "This device is registered. The fingerprint or screen lock is not asked again when its push token changes."
                    } else {
                        "This device is no longer told anything."
                    }
                    working = false
                    fleet.devices.refresh()
                }
            },
            Modifier.padding(horizontal = 8.dp).testTag("notifications.toggle"), ButtonKind.text, enabled = !working,
        )
        if (push.ownedByAnother) {
            // Another login registered this install's id: only they register or revoke it, so this one takes a new id.
            FleetButton(
                "Register as a new device",
                {
                    working = true
                    scope.launch {
                        val stopped = push.enableAsNewDevice()
                        failed = stopped != null
                        message = stopped ?: "This device is registered under a new device id. The earlier one stays listed under its login until they revoke it."
                        working = false
                        fleet.devices.refresh()
                    }
                },
                Modifier.padding(horizontal = 8.dp).testTag("notifications.newdevice"), ButtonKind.text, enabled = !working,
            )
        }
        Hairline()

        val devices = fleet.devices.collect()
        LaunchedEffect(devices.value) { push.reconcile(devices.value) }
        val health = devices.value?.push ?: fleet.attention.collect().value?.push
        SectionHeading("Delivery", health?.state?.replace("_", " "))
        if (health != null) {
            val glyph = if (health.isDelivering) Glyph.dot else if (health.state == "idle") Glyph.ring else Glyph.triangle
            val tone = if (health.isDelivering) Tone.blue else if (health.state == "idle") Tone.neutral else Tone.orange
            PlainRow(glyph, tone, Modifier.semantics(mergeDescendants = true) {}.testTag("notifications.health")) {
                Text(
                    if (health.isDelivering) "Push is delivering" else if (health.state == "idle") "Push is not set up" else "Push is not delivering",
                    style = Type.rowTitle,
                )
                CodeText(health.detail ?: "", style = Type.detail, color = Palette.secondary)
            }
            val notifier = health.notifier
            if (notifier != null) {
                Fact("Notifier", "Last report ${clock.since(notifier.reportedAt)} ago", ok = true)
                Service("APNs (iPhone, iPad)", notifier.apns)
                Service("FCM (Android)", notifier.fcm)
            } else {
                Fact("Notifier", if (health.configured == false) "Not configured on this collector" else "Has never reported", ok = false)
            }
        } else if (devices.freshness.missed > 0) {
            EmptyRow("This collector does not serve push yet.", Glyph.triangle, Tone.orange)
        }
        NavigationRow({ app.navigator.push(Route.Devices) }, Modifier.testTag("notifications.devices")) {
            Text("Devices", style = Type.rowTitle)
            Text(deviceSummary(devices.value), style = Type.detail)
        }

        SectionHeading("What is sent")
        Sent(Glyph.diamond, Tone.orange, "A pool nothing can serve", "Offline or without a runner, with jobs waiting. Time sensitive.")
        Sent(Glyph.dashedRing, Tone.violet, "A request waiting for a decision", "It opens Coordination. Nothing is decided from a notification.")
        Sent(Glyph.triangle, Tone.orange, "An agent that stopped reporting", "After two minutes of silence.")
        Sent(Glyph.check, Tone.blue, "An action you asked to follow", "An ongoing notification while it is in flight, one notification at its end.")
    }
}

private fun deviceSummary(list: DeviceList?): String {
    if (list == null) return "Not read"
    val dead = list.devices.count { it.hasToken == false }
    return "${list.devices.size} registered" + if (dead > 0) " · $dead cannot be pushed to" else ""
}

/** A name and what is in place, with its mark: a dot for in place, a triangle for what is missing. */
@Composable
private fun Fact(name: String, value: String, ok: Boolean) {
    FactRow(name, value, glyph = if (ok) Glyph.dot else Glyph.triangle, tone = if (ok) Tone.blue else Tone.orange)
}

@Composable
private fun Service(name: String, service: PushHealth.Service?) {
    if (service != null) Fact(name, if (service.state == "ok") "Ready" else service.detail?.takeIf { it.isNotEmpty() } ?: "Unavailable", service.state == "ok")
}

@Composable
private fun Sent(glyph: Glyph, tone: Tone, title: String, detail: String) {
    PlainRow(glyph, tone, Modifier.semantics(mergeDescendants = true) {}) {
        Text(title, style = Type.rowTitle)
        Text(detail, style = Type.detail)
    }
}

/** More → Devices: every device registered for push with this collector, and the way to remove one. */
@Composable
fun DevicesScreen() {
    val app = LocalApp.current
    val push = app.push
    val scope = rememberCoroutineScope()
    var revoking by remember { mutableStateOf<PushDevice?>(null) }
    var message by remember { mutableStateOf<String?>(null) }
    ScreenFrame(
        bar = { _, _ -> FleetBar("Devices", back = true) },
        needs = { listOf(it.devices) },
    ) { fleet, clock ->
        val feed = fleet.devices.collect()
        val list = feed.value
        val login = app.session?.account?.who?.login

        fun revoke(device: PushDevice) {
            scope.launch {
                message = null
                if (device.deviceID == push.ownID && push.registered) {
                    message = push.disable()
                } else {
                    message = revokeAs(app.session?.account, device)
                }
                fleet.devices.refresh()
            }
        }

        SectionHeading("Registered for push", list?.let { "${it.devices.size}" }, top = 8.dp)
        message?.let {
            Text(it, Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 10.dp), style = Type.detail, color = Palette.orangeText)
            Hairline()
        }
        if (list != null) {
            if (list.devices.isEmpty()) EmptyRow("No device is registered. Turn notifications on under More → Notifications.", Glyph.ring, Tone.neutral)
            for (device in list.devices) {
                DeviceRow(device, clock, own = device.deviceID == push.ownID, mine = login != null && device.login == login) { revoking = device }
            }
        } else if (feed.freshness.missed > 0) {
            EmptyRow("This collector does not serve push yet.", Glyph.triangle, Tone.orange)
        }
        revoking?.let { device ->
            AlertDialog(
                onDismissRequest = { revoking = null },
                containerColor = Palette.tonal,
                title = { Text("Revoke ${device.name ?: "this device"}?", style = Type.sheetTitle) },
                text = { Text("It is told nothing more until its app registers again. Its sign-in is not touched.", style = Type.detail) },
                confirmButton = {
                    TextButton({
                        revoking = null
                        revoke(device)
                    }) { Text("Revoke", style = Type.button, color = Palette.orangeText) }
                },
                dismissButton = { TextButton({ revoking = null }) { Text("Cancel", style = Type.button, color = Palette.blueText) } },
            )
        }
    }
}

@Composable
private fun DeviceRow(device: PushDevice, clock: Clock, own: Boolean, mine: Boolean, revoke: () -> Unit) {
    val dead = device.hasToken == false
    val failed = device.lastDelivery?.outcome == "failed"
    val bad = dead || failed
    RowFrame {
        RowMark(if (bad) Glyph.triangle else Glyph.dot, if (bad) Tone.orange else Tone.blue)
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
            Text((device.name ?: device.deviceID) + if (own) " · this device" else "", style = Type.rowTitle)
            Text(
                listOf(
                    if (device.platform == "android") "Android" else "iOS", device.login ?: "", device.appBuild ?: "",
                    "registered ${clock.since(device.registeredAt)} ago",
                ).filter { it.isNotEmpty() }.joinToString(" · "),
                style = Type.detail,
            )
            Text(delivery(device, clock), style = Type.detail, color = if (bad) Palette.orangeText else Palette.secondary)
        }
        // A device may be removed by its own login; another login's is theirs to remove.
        if (own || mine) FleetButton("Revoke", revoke, Modifier.testTag("device.revoke.${device.deviceID}"), ButtonKind.text)
    }
}

private fun delivery(device: PushDevice, clock: Clock): String {
    device.unreachable?.let { return it }
    val last = device.lastDelivery
    val outcome = last?.outcome ?: return "Nothing sent yet"
    val whenText = "${clock.since(last.at)} ago"
    return if (outcome == "delivered") "Last push accepted $whenText" else "Last push failed $whenText: ${last.detail ?: "no reason given"}"
}

/** Removes another device of this login, as its operator: the token is read behind the prompt. Returns what went wrong, or null. */
private suspend fun revokeAs(account: Account?, device: PushDevice): String? {
    if (account == null || !account.vault.holdsToken()) return "Sign in to revoke another device."
    val token = try {
        account.vault.read("Revoke ${device.name ?: "a device"}")
    } catch (_: VaultError) {
        return "The token was not read, so nothing was revoked."
    }
    val answer = try {
        account.client.post("/api/devices/${device.deviceID}/revoke", JsonObject(emptyMap()), token)
    } catch (_: CollectorError) {
        return "The collector did not answer; the device is still registered."
    }
    return if (answer.status == 200) null else answer.body["error"].string ?: "The collector answered ${answer.status}; the device is still registered."
}
