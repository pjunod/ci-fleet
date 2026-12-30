package tv.plurx.cifleet.core.control

sealed class VaultError(message: String) : Exception(message) {
    /** No token is kept for this collector. */
    data object Empty : VaultError("No token is kept.") {
        private fun readResolve(): Any = Empty
    }

    /** The person cancelled the prompt, or did not pass it. */
    data class Denied(val reason: String) : VaultError(reason)

    /** The device has no screen lock, so nothing can guard a token and none is kept. */
    data object NoScreenLock : VaultError("This device has no screen lock.") {
        private fun readResolve(): Any = NoScreenLock
    }

    /** The Keystore refused, in its words. */
    data class Keystore(val reason: String) : VaultError(reason)
}

/**
 * Where the operator's token lives. Using the key that guards it is what asks for the fingerprint,
 * the face or the screen lock: there is no other way to the token and no setting that skips the prompt.
 *
 * Every function fails with [VaultError].
 */
interface TokenVault {
    /**
     * Keeps the token, replacing any kept before. On Android the key is used to seal it too, so
     * this prompts as a read does (docs/mobile/PLAN.md D5). `reason` is what the prompt says.
     */
    suspend fun store(token: String, reason: String)

    /** The token, after the person has shown they are present. `reason` is what the prompt says. */
    suspend fun read(reason: String): String

    /** Whether a token is kept, without reading it. No prompt. */
    suspend fun holdsToken(): Boolean

    /** Drops the token and its key. No prompt. */
    suspend fun remove()
}
