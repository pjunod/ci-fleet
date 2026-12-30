package tv.plurx.cifleet.core

import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertNotNull
import kotlin.test.assertTrue
import kotlinx.coroutines.runBlocking
import org.junit.Assume.assumeTrue
import org.junit.Test
import tv.plurx.cifleet.core.control.ControlClient
import tv.plurx.cifleet.core.net.CollectorClient
import tv.plurx.cifleet.core.net.CollectorEndpoint
import tv.plurx.cifleet.core.net.CollectorError

/**
 * The real OkHttp transport against the fixture's HTTPS listener (`tests/coordination_fixture.py --tls`,
 * docs/mobile/ACCESS.md). It runs when the listeners are named, and is skipped otherwise:
 *
 *     CIFLEET_TLS_URL=https://localhost:8794            its authority in the test JVM's trust store
 *     CIFLEET_TLS_UNTRUSTED_URL=https://localhost:8796  a fixture under another authority
 *
 * The JVM trusts the fixture's authority through `JAVA_TOOL_OPTIONS=-Djavax.net.ssl.trustStore=...`
 * (a copy of the JDK's `cacerts` with `ca.pem` imported). On a device the collector's certificate is a
 * public one (`tailscale cert`), so the platform's own trust store is what decides, as here.
 */
class LiveTlsTest {
    private fun endpoint(name: String): CollectorEndpoint {
        val url = System.getenv(name).orEmpty()
        assumeTrue("no $name: no TLS fixture to reach", url.isNotEmpty())
        return CollectorEndpoint.parse(url).also {
            assertEquals(CollectorEndpoint.Reach.https, it.reach)
            assertTrue(it.carriesToken)
        }
    }

    @Test
    fun readsAndASignInArriveOverTlsUnderATrustedAuthority() = runBlocking {
        val endpoint = endpoint("CIFLEET_TLS_URL")
        val reading = CollectorClient(endpoint).attention()
        assertNotNull(reading.value.counts)
        assertNotNull(reading.now, "the collector's own clock came with the answer")
        val who = ControlClient(endpoint).whoami("fixture")
        assertEquals(listOf("sam", "127.0.0.1"), listOf(who.login, who.address))
        assertTrue(who.canWrite)
    }

    @Test
    fun anAuthorityTheDeviceDoesNotTrustIsRefusedBeforeAnythingIsSent() {
        val endpoint = endpoint("CIFLEET_TLS_UNTRUSTED_URL")
        assertFailsWith<CollectorError.Unreachable> { runBlocking { CollectorClient(endpoint).attention() } }
        assertFailsWith<CollectorError.Unreachable> { runBlocking { ControlClient(endpoint).whoami("fixture") } }
    }
}
