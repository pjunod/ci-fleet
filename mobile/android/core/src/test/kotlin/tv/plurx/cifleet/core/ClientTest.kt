package tv.plurx.cifleet.core

import java.io.IOException
import java.io.InterruptedIOException
import java.net.URI
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue
import kotlinx.coroutines.test.runTest
import org.junit.Test
import tv.plurx.cifleet.core.control.ControlClient
import tv.plurx.cifleet.core.net.CollectorClient
import tv.plurx.cifleet.core.net.CollectorEndpoint
import tv.plurx.cifleet.core.net.CollectorError
import tv.plurx.cifleet.core.net.HttpRequest
import tv.plurx.cifleet.core.net.HttpResponse
import tv.plurx.cifleet.core.net.OkHttpTransport
import tv.plurx.cifleet.core.net.Transport

/** One scripted answer: a response, or the failure the transport raises. */
typealias Answer = Result<HttpResponse>

fun answer(status: Int, headers: Map<String, String> = emptyMap(), body: ByteArray = ByteArray(0)): Answer =
    Result.success(HttpResponse(status, headers, body))

fun lost(error: IOException): Answer = Result.failure(error)

/** A transport that answers from a script and records what it was asked. */
class Recorded(answers: List<Answer>) : Transport {
    private val answers = answers.toMutableList()
    private val requests = mutableListOf<HttpRequest>()

    override suspend fun send(request: HttpRequest): HttpResponse {
        val answer = synchronized(this) {
            requests.add(request)
            if (answers.isEmpty()) Result.failure(IOException("Could not connect to the server.")) else answers.removeAt(0)
        }
        return answer.getOrThrow()
    }

    val asked: List<HttpRequest> get() = synchronized(this) { requests.toList() }
}

fun HttpRequest.path(): String = URI(url).path

class EndpointTest {
    @Test
    fun httpsAnywhereAndHTTPOnlyOnTheOperatorsOwnNetwork() {
        assertEquals(
            "https://fleet.example.ts.net:8443",
            CollectorEndpoint.parse(" https://fleet.example.ts.net:8443/ ").base,
        )
        for (local in listOf("http://127.0.0.1:8791", "http://localhost:8791", "http://[::1]:8791", "http://127.8.9.10", "http://LOCALHOST")) {
            assertEquals(CollectorEndpoint.Reach.loopback, CollectorEndpoint.parse(local).reach, local)
        }
        // The collector's LAN, as its own operator transport lists it; the emulator's 10.0.2.2 is one such address.
        for (lan in listOf("http://192.168.50.25:8080", "http://10.0.2.2:8792", "http://172.16.0.1", "http://172.31.255.254", "http://[fd7a:115c:a1e0::1]:8080")) {
            val endpoint = CollectorEndpoint.parse(lan)
            assertEquals(CollectorEndpoint.Reach.privateLAN, endpoint.reach, lan)
            assertTrue(endpoint.carriesToken, lan)
        }
        // A tailnet address is read over plain HTTP; the collector takes no token there, so none is sent.
        for (tailnet in listOf("http://100.64.0.1:8080", "http://100.127.255.254")) {
            val endpoint = CollectorEndpoint.parse(tailnet)
            assertEquals(CollectorEndpoint.Reach.tailnet, endpoint.reach, tailnet)
            assertTrue(!endpoint.carriesToken, tailnet)
        }
        assertTrue(CollectorEndpoint.parse("https://100.64.0.1:8443").carriesToken)
        val remotes = listOf(
            "http://8.8.8.8", "http://172.32.0.1", "http://172.15.0.1", "http://100.63.0.1", "http://100.128.0.1", "http://192.169.0.1",
            "http://[2001:db8::1]", "http://[fe80::1]", "http://127.0.0.1.example.com", "http://fleet.example.ts.net", "http://host3.local",
            // A name under `.localhost` is a name: only `localhost` itself and the loopback addresses are this device.
            "http://fixture.localhost", "http://evil.example.localhost:8791", "http://localhost.example.com",
        )
        assertEquals(CollectorEndpoint.Reach.https, CollectorEndpoint.parse("https://fixture.localhost").reach)
        for (remote in remotes) {
            val error = assertFailsWith<CollectorEndpoint.InvalidEndpoint>(remote) { CollectorEndpoint.parse(remote) }
            assertEquals(CollectorEndpoint.Invalid.needsHTTPS, error.reason, remote)
        }
        for (junk in listOf("", "fleet", "ftp://host", "https://user@host", "https://host/path", "https://host?x=1")) {
            val error = assertFailsWith<CollectorEndpoint.InvalidEndpoint>(junk) { CollectorEndpoint.parse(junk) }
            assertEquals(CollectorEndpoint.Invalid.notAURL, error.reason, junk)
        }
    }

    /** The same list as `EndpointTests.testAHostIsANameOrAnAddressAndAPortIsAPort` on iOS. */
    @Test
    fun aHostIsANameOrAnAddressAndAPortIsAPort() {
        // An escape, a character no host name has, or a port no client can dial: none is an address, over either scheme.
        val junk = listOf(
            "http://evil.example%2f.localhost", "http://10.0.0.1%2f", "https://host%41", "http://[::1%25en0]:8791",
            "http://10.0.0.1:99999", "http://10.0.0.1:0", "https://fleet.example.ts.net:65536", "http://10.0.0.1:99999999999",
            "https://ex_ample.com", "https://-a.example", "https://a-.example", "https://exa mple.com", "https://höst.example", "https://a..b",
        )
        for (text in junk) {
            val error = assertFailsWith<CollectorEndpoint.InvalidEndpoint>(text) { CollectorEndpoint.parse(text) }
            assertEquals(CollectorEndpoint.Invalid.notAURL, error.reason, text)
        }
        assertEquals("http://10.0.0.1:65535", CollectorEndpoint.parse("http://10.0.0.1:65535").base)
        assertEquals("http://10.0.0.1:1", CollectorEndpoint.parse("http://10.0.0.1:1").base)
        assertEquals("https://host3-b.tail1234.ts.net", CollectorEndpoint.parse("https://HOST3-b.tail1234.ts.net").base)
    }
}

class TransportTest {
    @Test
    fun aRequestThatCannotBeMadeIsAFailedRequestNotACrash() = runTest {
        val transport = OkHttpTransport(timeoutSeconds = 1)
        // An address kept by an earlier build, and a credential with a line break pasted in: OkHttp
        // refuses both with IllegalArgumentException, which no caller of a transport expects.
        assertFailsWith<IOException> { transport.send(HttpRequest("GET", "http://10.0.0.1:99999/api/attention")) }
        assertFailsWith<IOException> {
            transport.send(HttpRequest("POST", "http://127.0.0.1:9/api/whoami", mapOf("Authorization" to "token abc\ndef"), ByteArray(0)))
        }
        assertFailsWith<IOException> {
            transport.send(HttpRequest("POST", "http://127.0.0.1:9/api/whoami", mapOf("Authorization" to "token caf\u00e9"), ByteArray(0)))
        }
    }

    @Test
    fun aTokenIsPrintableASCIIWithNoSpace() {
        for (token in listOf("fixture", "0123456789abcdef0123456789abcdef01234567", "a-b_c.d~e")) assertTrue(ControlClient.isToken(token), token)
        for (junk in listOf("", "two words", "line\nbreak", "tab\there", "caf\u00e9", "nul\u0000", "del\u007f")) {
            assertFalse(ControlClient.isToken(junk), junk)
        }
    }
}

class ConnectionFailureTest {
    private fun said(error: java.io.IOException, host: String? = null) = (CollectorError.of(error, host) as CollectorError.Unreachable).reason

    @Test
    fun aFailedConnectionIsSaidInWordsAPersonCanActOn() {
        val untrusted = javax.net.ssl.SSLHandshakeException("handshake").apply {
            initCause(java.security.cert.CertificateException(java.security.cert.CertPathValidatorException("Trust anchor for certification path not found.")))
        }
        assertEquals("The collector's certificate is not one this device trusts, or it is for another name.", said(untrusted))
        assertEquals(
            "The collector's certificate is not one this device trusts, or it is for another name.",
            said(javax.net.ssl.SSLPeerUnverifiedException("Hostname 10.0.2.2 not verified")),
        )
        val expired = javax.net.ssl.SSLHandshakeException("handshake").apply { initCause(java.security.cert.CertificateExpiredException("NotAfter")) }
        assertEquals("The collector's certificate has expired or is not valid yet.", said(expired))
        assertEquals(
            "No secure connection could be made. The address may not be the collector's HTTPS port.",
            said(javax.net.ssl.SSLException("Unrecognized SSL message, plaintext connection?")),
        )
        assertEquals(
            "host3.tail1234.ts.net was not found. It is a tailnet name: is Tailscale connected on this device?",
            said(java.net.UnknownHostException("host3.tail1234.ts.net"), "host3.tail1234.ts.net"),
        )
        assertEquals("Connection refused", said(java.net.ConnectException("Connection refused"), "10.0.2.2"))
        assertEquals(CollectorError.TimedOut, CollectorError.of(java.net.SocketTimeoutException("timeout")))
        assertEquals("fleet.example.ts.net", CollectorEndpoint.parse("https://fleet.example.ts.net:8443").host)
        assertEquals("fd7a:115c:a1e0::1", CollectorEndpoint.parse("http://[fd7a:115c:a1e0::1]:8080").host)
    }
}

class ClientTest {
    private fun client(answers: List<Answer>): Pair<CollectorClient, Recorded> {
        val transport = Recorded(answers)
        return CollectorClient(CollectorEndpoint.parse("http://127.0.0.1:8791"), transport) to transport
    }

    @Test
    fun a304ReturnsTheHeldValueDatedByTheNewAnswer() = runTest {
        val body = Fixtures.text("attention").encodeToByteArray()
        val (client, transport) = client(
            listOf(
                answer(200, mapOf("ETag" to "W/\"abc\"", "X-CI-Fleet-Now" to "1000", "X-CI-Fleet-Generated" to "996"), body),
                answer(304, mapOf("ETag" to "W/\"abc\"", "X-CI-Fleet-Now" to "1005", "X-CI-Fleet-Generated" to "1001")),
            ),
        )
        val first = client.attention()
        val second = client.attention()

        assertEquals(listOf(false, true), listOf(first.unchanged, second.unchanged))
        assertEquals(first.value, second.value)
        assertEquals(listOf<Long?>(1000, 996, 1005, 1001), listOf(first.now, first.generated, second.now, second.generated))
        assertNull(transport.asked[0].headers["If-None-Match"])
        assertEquals("W/\"abc\"", transport.asked[1].headers["If-None-Match"])
        assertNull(transport.asked[1].headers["Authorization"], "reads carry no credential")
        assertEquals("http://127.0.0.1:8791/api/attention", transport.asked[0].url)
    }

    @Test
    fun generatedFallsBackToTheBodyAndTheActorIsAQuery() = runTest {
        val (client, transport) = client(listOf(answer(200, emptyMap(), Fixtures.text("attention-actor").encodeToByteArray())))
        val reading = client.attention(actor = "sam")
        assertEquals(reading.value.generated, reading.generated)
        assertNull(reading.now)
        assertEquals("actor=sam", URI(transport.asked[0].url).rawQuery)
    }

    @Test
    fun failuresAreTheCasesTheScreenTellsApart() = runTest {
        val outcomes = listOf<Pair<Answer, CollectorError>>(
            lost(InterruptedIOException("timeout")) to CollectorError.TimedOut,
            answer(404) to CollectorError.NotServed,
            answer(503) to CollectorError.Status(503),
            answer(304) to CollectorError.Status(304),
        )
        for ((answer, expected) in outcomes) {
            val (client, _) = client(listOf(answer))
            try {
                client.attention()
                throw AssertionError("expected $expected")
            } catch (error: CollectorError) {
                assertEquals(expected, error)
            }
        }
        val unreachable = client(listOf(lost(IOException("Could not connect to the server.")))).first
        try {
            unreachable.attention()
            throw AssertionError("expected unreachable")
        } catch (error: CollectorError) {
            assertTrue(error is CollectorError.Unreachable, "$error")
        }
        val undecodable = client(listOf(answer(200, emptyMap(), "[]".encodeToByteArray()))).first
        try {
            undecodable.attention()
            throw AssertionError("expected undecodable")
        } catch (error: CollectorError) {
            assertTrue(error is CollectorError.Undecodable, "$error")
        }
    }
}
