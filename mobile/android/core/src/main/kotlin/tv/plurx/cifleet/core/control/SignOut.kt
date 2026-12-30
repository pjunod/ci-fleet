package tv.plurx.cifleet.core.control

import tv.plurx.cifleet.core.net.CollectorError
import tv.plurx.cifleet.core.push.DeviceError
import tv.plurx.cifleet.core.push.DeviceRegistrar

/** What signing out left at the collector. On the device nothing is left either way. */
data class SignedOut(
    /** The collector was told to forget the token: the person passed the prompt and it answered. */
    val tokenForgotten: Boolean,
    /** This device's push registration is gone from the collector, or it had none. */
    val deviceRemoved: Boolean,
) {
    /** As sentences for the screen; the iOS type says the same. */
    val words: String
        get() = (if (tokenForgotten) FORGOTTEN else NOT_TOLD) + if (deviceRemoved) "" else " $STILL_LISTED"

    companion object {
        const val FORGOTTEN = "Signed out. The collector has forgotten the token."
        const val NOT_TOLD = "Signed out on this device. The collector was not told; what it remembers of the token lapses within 5 minutes."
        const val STILL_LISTED = "It still lists this device for notifications: revoke it under More, Devices, from a signed-in device."
    }
}

/**
 * Signs out of one collector, in the order that leaves nothing of this device behind there.
 *
 * First the device removes its own push registration, with its device token. That needs no prompt, so
 * it is done whether or not the person then passes one; done later, the registration would outlive
 * the sign-out with nothing on this device left to remove it. Then the collector is told to forget the
 * operator's token, which does need the prompt. Last, both tokens are dropped from this device,
 * whatever the collector said.
 */
suspend fun signOut(client: ControlClient, vault: TokenVault, registrar: DeviceRegistrar): SignedOut {
    val deviceRemoved = try {
        registrar.unregister()
        true
    } catch (_: DeviceError.NotRegistered) {
        true
    } catch (_: DeviceError) {
        false
    }
    val tokenForgotten = try {
        client.signOut(vault.read("Sign out of the collector"))
        true
    } catch (_: VaultError) {
        false
    } catch (_: CollectorError) {
        false
    }
    try {
        vault.remove()
    } catch (_: VaultError) {
        // The sealed token is gone either way; a key the Keystore will not delete opens nothing.
    }
    return SignedOut(tokenForgotten, deviceRemoved)
}
