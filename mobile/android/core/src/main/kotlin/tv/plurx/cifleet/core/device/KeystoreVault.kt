package tv.plurx.cifleet.core.device

import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyPermanentlyInvalidatedException
import android.security.keystore.KeyProperties
import android.security.keystore.StrongBoxUnavailableException
import java.security.GeneralSecurityException
import java.security.KeyStore
import java.util.Base64
import java.util.UUID
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec
import tv.plurx.cifleet.core.control.TokenVault
import tv.plurx.cifleet.core.control.VaultError
import tv.plurx.cifleet.core.net.CollectorEndpoint

/** Has the person unlock one use of a Keystore key. Fails with [VaultError.Denied]. */
fun interface CipherAuthorizer {
    suspend fun authorize(cipher: Cipher, reason: String): Cipher
}

/** The keys that seal tokens, by name: the Android Keystore on a device ([AndroidKeystoreKeys]). */
interface VaultKeys {
    /**
     * Makes a key under `alias` and returns a cipher that seals with it once the person has unlocked it.
     *
     * @throws VaultError when no key can be made: [VaultError.NoScreenLock] on a device nothing locks.
     */
    fun create(alias: String): Cipher

    /**
     * A cipher that opens what `alias` sealed with `iv`, once unlocked; null when the key is not there
     * or is gone for good (the screen lock was removed, the biometrics replaced).
     *
     * @throws VaultError
     */
    fun open(alias: String, iv: ByteArray): Cipher?

    /** @throws VaultError */
    fun delete(alias: String)

    /** The names of the keys that start with `prefix`. */
    fun aliases(prefix: String): List<String>
}

/**
 * The token sealed with an AES-256-GCM key that never leaves the Keystore (StrongBox when the device
 * has one), and that the Keystore lets be used once per authentication: a class 3 biometric or the
 * screen lock, asked through the system prompt that carries the cipher. The ciphertext sits in the
 * app's DataStore; without the prompt it opens for nobody, this app included.
 *
 * The keys and the ciphertext are named for the collector's origin, so a token validated against one
 * collector is never read for another. Each sealing has a key of its own, named in the ciphertext's
 * record (`key:iv:ciphertext`): a new token is sealed under a new key, and the token kept before and
 * its key are dropped only once that is done.
 */
class KeystoreVault(
    endpoint: CollectorEndpoint,
    private val store: DeviceStore,
    private val authorizer: CipherAuthorizer,
    private val keys: VaultKeys = AndroidKeystoreKeys,
) : TokenVault {
    private val account = endpoint.base

    /** What every key of this collector's is named with; the sealed token's record says which one opens it. */
    private val prefix = "tv.plurx.cifleet.operator-token.$account#"

    private class Sealed(val key: String, val iv: ByteArray, val text: ByteArray)

    private suspend fun sealed(): Sealed? {
        val parts = store.sealedToken(account)?.split(":")?.takeIf { it.size == 3 } ?: return null
        return try {
            Sealed(parts[0], Base64.getDecoder().decode(parts[1]), Base64.getDecoder().decode(parts[2]))
        } catch (_: IllegalArgumentException) {
            null
        }
    }

    override suspend fun store(token: String, reason: String) {
        // Until the new token is sealed, the one kept before stays as it was: a prompt that is
        // cancelled, or a Keystore that refuses, leaves the person signed in as they were.
        val name = UUID.randomUUID().toString()
        val cipher = keys.create(prefix + name)
        val made = try {
            val unlocked = authorizer.authorize(cipher, reason)
            Sealed(name, unlocked.iv, unlocked.doFinal(token.encodeToByteArray()))
        } catch (error: GeneralSecurityException) {
            discard(prefix + name)
            throw refusal(error)
        } catch (error: VaultError) {
            discard(prefix + name)
            throw error
        }
        val encoder = Base64.getEncoder()
        store.setSealedToken(account, "${made.key}:${encoder.encodeToString(made.iv)}:${encoder.encodeToString(made.text)}")
        // Only now is the earlier key of no use.
        prune(keep = prefix + name)
    }

    override suspend fun read(reason: String): String {
        val sealed = sealed() ?: throw VaultError.Empty
        val cipher = keys.open(prefix + sealed.key, sealed.iv)
        if (cipher == null) {
            // Nothing can open what is kept any more.
            remove()
            throw VaultError.Empty
        }
        return try {
            authorizer.authorize(cipher, reason).doFinal(sealed.text).decodeToString()
        } catch (error: GeneralSecurityException) {
            throw refusal(error)
        }
    }

    override suspend fun holdsToken(): Boolean = sealed() != null

    override suspend fun remove() {
        store.setSealedToken(account, null)
        prune(keep = null)
    }

    /** Deletes this collector's keys but `keep`: the one before a new sealing, or one a failed sealing left. */
    private fun prune(keep: String?) {
        for (alias in keys.aliases(prefix)) if (alias != keep) keys.delete(alias)
    }

    /** Drops the key of a sealing that did not happen; what stopped the sealing is what is reported. */
    private fun discard(alias: String) {
        try {
            keys.delete(alias)
        } catch (_: VaultError) {
            // It opens nothing, and the next sealing or sign-out prunes it.
        }
    }
}

private fun refusal(error: Exception): VaultError {
    val words = error.message ?: error.javaClass.simpleName
    // What key generation answers when no screen lock (or no biometric with one) is set up.
    return if (words.contains("secure lock screen", ignoreCase = true) || words.contains("must be enrolled", ignoreCase = true)) {
        VaultError.NoScreenLock
    } else {
        VaultError.Keystore(words)
    }
}

/** The Android Keystore. Every key needs its own authentication for every use. */
object AndroidKeystoreKeys : VaultKeys {
    private const val ANDROID_KEYSTORE = "AndroidKeyStore"
    private const val TRANSFORMATION = "AES/GCM/NoPadding"

    private fun keystore(): KeyStore = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }

    private fun newKey(alias: String): SecretKey {
        fun spec(strongBox: Boolean) = KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .setUserAuthenticationRequired(true)
            // Zero seconds: every use of the key needs its own authentication.
            .setUserAuthenticationParameters(0, KeyProperties.AUTH_BIOMETRIC_STRONG or KeyProperties.AUTH_DEVICE_CREDENTIAL)
            .setIsStrongBoxBacked(strongBox)
            .build()
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE)
        return try {
            generator.init(spec(strongBox = true))
            generator.generateKey()
        } catch (_: StrongBoxUnavailableException) {
            generator.init(spec(strongBox = false))
            generator.generateKey()
        }
    }

    override fun create(alias: String): Cipher = try {
        Cipher.getInstance(TRANSFORMATION).apply { init(Cipher.ENCRYPT_MODE, newKey(alias)) }
    } catch (error: GeneralSecurityException) {
        throw refusal(error)
    } catch (_: IllegalStateException) {
        // The Keystore makes no authenticated key on a device nothing locks.
        throw VaultError.NoScreenLock
    }

    override fun open(alias: String, iv: ByteArray): Cipher? = try {
        (keystore().getKey(alias, null) as? SecretKey)?.let { key ->
            Cipher.getInstance(TRANSFORMATION).apply { init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, iv)) }
        }
    } catch (_: KeyPermanentlyInvalidatedException) {
        // The screen lock was removed or the biometrics replaced: the key is gone for good.
        null
    } catch (error: GeneralSecurityException) {
        throw refusal(error)
    }

    override fun delete(alias: String) {
        try {
            keystore().deleteEntry(alias)
        } catch (error: GeneralSecurityException) {
            throw refusal(error)
        }
    }

    override fun aliases(prefix: String): List<String> = try {
        keystore().aliases().toList().filter { it.startsWith(prefix) }
    } catch (error: GeneralSecurityException) {
        throw refusal(error)
    }
}
