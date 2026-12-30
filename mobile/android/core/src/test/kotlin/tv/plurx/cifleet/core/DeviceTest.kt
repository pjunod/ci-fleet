package tv.plurx.cifleet.core

import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import java.io.File
import java.nio.file.Files
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec
import javax.xml.parsers.DocumentBuilderFactory
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertTrue
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.joinAll
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import org.junit.Test
import org.w3c.dom.Element
import tv.plurx.cifleet.core.control.ControlRequest
import tv.plurx.cifleet.core.control.PendingControl
import tv.plurx.cifleet.core.control.VaultError
import tv.plurx.cifleet.core.device.CipherAuthorizer
import tv.plurx.cifleet.core.device.DeviceStore
import tv.plurx.cifleet.core.device.KeystoreVault
import tv.plurx.cifleet.core.device.VaultKeys
import tv.plurx.cifleet.core.net.CollectorEndpoint

/** A device's store on a file of the test's own, as the app has it on the device's. */
private fun withStore(test: suspend (DeviceStore) -> Unit) {
    val folder = Files.createTempDirectory("cifleet-store").toFile()
    val job = Job()
    try {
        val store = PreferenceDataStoreFactory.create(scope = CoroutineScope(Dispatchers.IO + job)) { File(folder, "cifleet.preferences_pb") }
        runBlocking {
            test(DeviceStore(store))
            job.cancelAndJoin()
        }
    } finally {
        folder.deleteRecursively()
    }
}

/** Keys in memory, with the Keystore's cipher: what a prompt would unlock is handed straight back. */
private class MemoryKeys : VaultKeys {
    val kept = mutableMapOf<String, SecretKey>()

    override fun create(alias: String): Cipher {
        val key = KeyGenerator.getInstance("AES").apply { init(256) }.generateKey()
        kept[alias] = key
        return Cipher.getInstance("AES/GCM/NoPadding").apply { init(Cipher.ENCRYPT_MODE, key) }
    }

    override fun open(alias: String, iv: ByteArray): Cipher? = kept[alias]?.let { key ->
        Cipher.getInstance("AES/GCM/NoPadding").apply { init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, iv)) }
    }

    override fun delete(alias: String) {
        kept.remove(alias)
    }

    override fun aliases(prefix: String): List<String> = kept.keys.filter { it.startsWith(prefix) }
}

/** The prompt, passed unless the test says the person did not. */
private class Prompt(var denial: String? = null) : CipherAuthorizer {
    override suspend fun authorize(cipher: Cipher, reason: String): Cipher {
        denial?.let { throw VaultError.Denied(it) }
        return cipher
    }
}

class DeviceStoreTest {
    private val endpoint = CollectorEndpoint.parse("http://127.0.0.1:8797")

    private fun control(number: Int) = PendingControl(
        ControlRequest.control("drain", target = "runner $number", reason = "", title = "Drain runner $number"), sentAt = 1_000L + number, attempts = 1,
    )

    @Test
    fun controlsKeptAtTheSameMomentAreAllKept() = withStore { store ->
        val pending = store.pending(endpoint)
        val controls = (1..40).map(::control)
        // Each put reads the list and writes it back: outside one transaction, some would write a list without the others.
        controls.map { control -> CoroutineScope(Dispatchers.Default).launch { pending.put(control) } }.joinAll()
        assertEquals(controls.map { it.id }.toSet(), pending.all().map { it.id }.toSet())
        // The same for the answers that settle them, with a retry counted on one meanwhile.
        val stays = controls.first()
        (controls.drop(1).map { control -> CoroutineScope(Dispatchers.Default).launch { pending.remove(control.id) } } +
            CoroutineScope(Dispatchers.Default).launch { pending.put(stays.copy(attempts = 2)) }).joinAll()
        assertEquals(listOf(stays.copy(attempts = 2)), pending.all())
    }

    @Test
    fun anInstallHasOneSessionAndOneDeviceIDHoweverOftenItIsAsked() = withStore { store ->
        val sessions = java.util.concurrent.ConcurrentHashMap.newKeySet<String>()
        val devices = java.util.concurrent.ConcurrentHashMap.newKeySet<String>()
        (1..20).map {
            CoroutineScope(Dispatchers.Default).launch {
                sessions.add(store.session().session)
                devices.add(store.deviceID())
            }
        }.joinAll()
        assertEquals(1, sessions.size, "$sessions")
        assertEquals(1, devices.size, "$devices")
    }

    @Test
    fun theFollowedActionsAreThoseOfTheCollectorInUse() = withStore { store ->
        assertTrue(store.watchedHere().isEmpty(), "no collector is named")
        store.setWatched(endpoint, setOf("a1", "b2"))
        assertTrue(store.watchedHere().isEmpty())
        store.setCollector(endpoint.base)
        assertEquals(setOf("a1", "b2"), store.watchedHere())
        store.setCollector("https://other.example.ts.net")
        assertTrue(store.watchedHere().isEmpty(), "another collector's actions are not this one's")
    }
}

class KeystoreVaultTest {
    private val endpoint = CollectorEndpoint.parse("http://127.0.0.1:8797")

    @Test
    fun aTokenIsSealedAndReadBackOnlyForItsCollector() = withStore { store ->
        val keys = MemoryKeys()
        val vault = KeystoreVault(endpoint, store, Prompt(), keys)
        assertFalse(vault.holdsToken())
        assertFailsWith<VaultError.Empty> { vault.read("read") }
        vault.store("first-token", "keep")
        assertTrue(vault.holdsToken())
        assertEquals("first-token", vault.read("read"))
        assertFalse(store.sealedToken(endpoint.base)!!.contains("first-token"), "what is kept is ciphertext")
        val other = KeystoreVault(CollectorEndpoint.parse("https://other.example.ts.net"), store, Prompt(), keys)
        assertFalse(other.holdsToken())
        assertFailsWith<VaultError.Empty> { other.read("read") }
    }

    @Test
    fun theTokenKeptBeforeStaysUntilTheNewOneIsSealed() = withStore { store ->
        val keys = MemoryKeys()
        val prompt = Prompt()
        val vault = KeystoreVault(endpoint, store, prompt, keys)
        vault.store("first-token", "keep")
        val first = keys.kept.keys.single()

        // The prompt for the new token is cancelled: the person is signed in as they were.
        prompt.denial = "The prompt was cancelled."
        assertFailsWith<VaultError.Denied> { vault.store("second-token", "keep") }
        prompt.denial = null
        assertEquals("first-token", vault.read("read"))
        assertEquals(setOf(first), keys.kept.keys, "the key of the sealing that did not happen is not left behind")

        // Sealed: now the earlier token and its key go.
        vault.store("second-token", "keep")
        assertEquals("second-token", vault.read("read"))
        assertEquals(1, keys.kept.size)
        assertFalse(keys.kept.containsKey(first))

        vault.remove()
        assertFalse(vault.holdsToken())
        assertTrue(keys.kept.isEmpty(), "signing out leaves no key")
    }

    @Test
    fun aKeyThatIsGoneLeavesNoTokenBehind() = withStore { store ->
        val keys = MemoryKeys()
        val vault = KeystoreVault(endpoint, store, Prompt(), keys)
        vault.store("first-token", "keep")
        // The screen lock was removed: the Keystore dropped the key.
        keys.kept.clear()
        assertFailsWith<VaultError.Empty> { vault.read("read") }
        assertFalse(vault.holdsToken(), "ciphertext nothing opens is not a kept token")
    }
}

/** What stays on the device (the app's manifest and its extraction rules, read as files). */
class DeviceBoundDataTest {
    private val main = File(System.getProperty("cifleet.app.main") ?: error("the system property cifleet.app.main is not set"))

    private fun document(file: File) = DocumentBuilderFactory.newInstance().newDocumentBuilder().parse(file).documentElement

    private fun children(parent: Element, name: String): List<Element> {
        val nodes = parent.getElementsByTagName(name)
        return (0 until nodes.length).map { nodes.item(it) as Element }
    }

    @Test
    fun theDevicesStoreIsLeftOutOfBackupAndOfATransferToAnotherDevice() {
        val application = children(document(File(main, "AndroidManifest.xml")), "application").single()
        assertEquals("@xml/data_extraction_rules", application.getAttribute("android:dataExtractionRules"))
        assertEquals("false", application.getAttribute("android:allowBackup"))
        val rules = document(File(main, "res/xml/data_extraction_rules.xml"))
        // DeviceStore is the DataStore named "cifleet": files/datastore/cifleet.preferences_pb.
        for (section in listOf("cloud-backup", "device-transfer")) {
            val excluded = children(children(rules, section).single(), "exclude").map { it.getAttribute("domain") to it.getAttribute("path") }
            assertTrue(("file" to "datastore") in excluded, "$section: $excluded")
            assertTrue(children(children(rules, section).single(), "include").isEmpty(), "$section includes nothing back")
        }
    }
}
