package tv.plurx.cifleet

import android.Manifest
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.graphics.Color
import android.os.Bundle
import androidx.activity.SystemBarStyle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.fragment.app.FragmentActivity
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.launch
import kotlinx.serialization.SerializationException
import kotlinx.serialization.json.JsonPrimitive
import tv.plurx.cifleet.core.model.FleetJson
import tv.plurx.cifleet.core.model.obj
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.push.Notifications
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.shell.RootScreen

/**
 * The one activity. It is a `FragmentActivity` because the biometric prompt is shown on one.
 *
 * `--es route fleet/host/host2` on the launch intent opens the app there (the screenshots do), and so
 * does a `cifleet://fleet/host/host2` link. In a debuggable build `--es collectorURL http://10.0.2.2:8792`
 * also points it at a fixture, and `--es push '{"type":"alert",…}'` shows a recorded push payload as
 * a notification; a release build takes its collector only from the person, in More.
 */
class MainActivity : FragmentActivity() {
    private lateinit var app: AppState
    private val localNetwork = registerForActivityResult(ActivityResultContracts.RequestPermission()) { app.checkLocalNetwork() }
    private val notifications = registerForActivityResult(ActivityResultContracts.RequestPermission()) { app.push.permissionAnswered(it) }

    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge(SystemBarStyle.dark(Color.TRANSPARENT), SystemBarStyle.dark(Color.TRANSPARENT))
        super.onCreate(savedInstanceState)
        app = AppState(applicationContext, lifecycleScope)
        app.attach(
            this,
            askForLocalNetwork = { localNetwork.launch(Manifest.permission.ACCESS_LOCAL_NETWORK) },
            askForNotifications = { notifications.launch(Manifest.permission.POST_NOTIFICATIONS) },
        )
        val debuggable = applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0
        val collector = if (debuggable && savedInstanceState == null) intent.getStringExtra("collectorURL") else null
        if (savedInstanceState == null) follow(intent)
        lifecycleScope.launch { app.start(collector) }
        setContent { RootScreen(app) }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        follow(intent)
    }

    /** Where the launch intent leads: a `route` extra, or a `cifleet://` link a notification or another app opened. */
    private fun follow(intent: Intent) {
        val link = intent.getStringExtra("route")?.let(Deeplink::parse) ?: intent.dataString?.let(Deeplink::parseUrl)
        link?.let(app.navigator::open)
        if (applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0) intent.getStringExtra("push")?.let(::present)
    }

    /**
     * Debug builds only: hands a recorded FCM `data` payload (a JSON object of string values, as
     * `mobile/contract/fixtures/push.json` has them) to the presenter the messaging service uses.
     */
    private fun present(payload: String) {
        val data = try {
            FleetJson.parseToJsonElement(payload).obj?.mapValues { it.value.string ?: (it.value as? JsonPrimitive)?.content ?: "" }
        } catch (_: SerializationException) {
            null
        } ?: return
        lifecycleScope.launch { Notifications.present(applicationContext, data) }
    }

    override fun onStart() {
        super.onStart()
        app.checkLocalNetwork()
        app.setVisible(true)
    }

    override fun onStop() {
        app.setVisible(false)
        super.onStop()
    }
}
