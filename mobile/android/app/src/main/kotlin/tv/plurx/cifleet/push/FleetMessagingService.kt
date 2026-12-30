package tv.plurx.cifleet.push

import com.google.firebase.messaging.FirebaseMessagingService
import com.google.firebase.messaging.RemoteMessage
import kotlinx.coroutines.runBlocking
import tv.plurx.cifleet.core.device.DeviceStore
import tv.plurx.cifleet.core.push.DeviceError

/**
 * Firebase's side of push. A message is handed to [Notifications], the one place that turns one into
 * a notification; a new push token is handed to the collector. Nothing here acts on the fleet.
 *
 * Both run on Firebase's own worker thread, which has about twenty seconds, so they wait for their
 * answer instead of leaving a coroutine behind a service that may be stopped.
 */
class FleetMessagingService : FirebaseMessagingService() {
    override fun onMessageReceived(message: RemoteMessage) {
        runBlocking { Notifications.present(applicationContext, message.data) }
    }

    override fun onNewToken(token: String) {
        runBlocking {
            try {
                PushRegistration(applicationContext, DeviceStore(applicationContext)).refresh(token)
            } catch (_: DeviceError) {
                // Not told: the app hands the token over when it is next opened.
            }
        }
    }
}
