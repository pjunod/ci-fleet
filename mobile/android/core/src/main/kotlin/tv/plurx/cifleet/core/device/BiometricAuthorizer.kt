package tv.plurx.cifleet.core.device

import androidx.biometric.BiometricManager.Authenticators.BIOMETRIC_STRONG
import androidx.biometric.BiometricManager.Authenticators.DEVICE_CREDENTIAL
import androidx.biometric.BiometricPrompt
import androidx.core.content.ContextCompat
import androidx.fragment.app.FragmentActivity
import javax.crypto.Cipher
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withContext
import tv.plurx.cifleet.core.control.VaultError

/**
 * The system's biometric prompt, carrying the cipher: the Keystore unlocks that one cipher when the
 * person passes it, with a fingerprint or a face of class 3 or with the screen lock.
 *
 * @param activity the activity on screen, or null when there is none to show a prompt on.
 */
class BiometricAuthorizer(private val activity: () -> FragmentActivity?) : CipherAuthorizer {
    override suspend fun authorize(cipher: Cipher, reason: String): Cipher = withContext(Dispatchers.Main.immediate) {
        val host = activity() ?: throw VaultError.Denied("The app is not on screen.")
        suspendCancellableCoroutine { continuation ->
            val prompt = BiometricPrompt(host, ContextCompat.getMainExecutor(host), object : BiometricPrompt.AuthenticationCallback() {
                override fun onAuthenticationSucceeded(result: BiometricPrompt.AuthenticationResult) {
                    val unlocked = result.cryptoObject?.cipher
                    if (!continuation.isActive) return
                    if (unlocked != null) {
                        continuation.resume(unlocked)
                    } else {
                        continuation.resumeWithException(VaultError.Denied("The prompt returned no key."))
                    }
                }

                override fun onAuthenticationError(code: Int, words: CharSequence) {
                    if (!continuation.isActive) return
                    val cancelled = code == BiometricPrompt.ERROR_USER_CANCELED || code == BiometricPrompt.ERROR_NEGATIVE_BUTTON ||
                        code == BiometricPrompt.ERROR_CANCELED
                    continuation.resumeWithException(VaultError.Denied(if (cancelled) "The prompt was cancelled." else words.toString()))
                }
                // A finger that does not match leaves the prompt up; only its end is an answer.
            })
            val info = BiometricPrompt.PromptInfo.Builder()
                .setTitle(reason)
                .setSubtitle("Your fingerprint, face or screen lock releases the token's key for this one use.")
                .setAllowedAuthenticators(BIOMETRIC_STRONG or DEVICE_CREDENTIAL)
                .setConfirmationRequired(false)
                .build()
            continuation.invokeOnCancellation { prompt.cancelAuthentication() }
            prompt.authenticate(info, BiometricPrompt.CryptoObject(cipher))
        }
    }
}
