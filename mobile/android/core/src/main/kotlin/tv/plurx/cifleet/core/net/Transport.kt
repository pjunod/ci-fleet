package tv.plurx.cifleet.core.net

import java.io.IOException
import java.util.concurrent.TimeUnit
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import kotlinx.coroutines.suspendCancellableCoroutine
import okhttp3.Call
import okhttp3.Callback
import okhttp3.ConnectionPool
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response

class HttpRequest(
    val method: String,
    val url: String,
    val headers: Map<String, String> = emptyMap(),
    val body: ByteArray? = null,
)

class HttpResponse(
    val status: Int,
    headers: Map<String, String> = emptyMap(),
    val body: ByteArray = ByteArray(0),
) {
    private val headers = headers.mapKeys { it.key.lowercase() }

    fun header(name: String): String? = headers[name.lowercase()]
}

/** What carries a request. OkHttp in the app; a recorded exchange in tests. Fails with [IOException]. */
fun interface Transport {
    suspend fun send(request: HttpRequest): HttpResponse
}

/**
 * OkHttp with nothing kept: no cache and no cookies, so nothing the collector says is written to disk
 * and no stale copy is ever served for a failure. The client revalidates itself (`If-None-Match`).
 * It does not retry: a missed read is a missed poll, and a control is sent again only by its own
 * state machine. OkHttp asks for gzip and inflates it when the caller names no encoding, which no caller here does.
 *
 * @param timeoutSeconds shorter than the poll interval, so a hung collector is a missed poll and not a
 *   queue of requests.
 */
class OkHttpTransport(timeoutSeconds: Long = 4) : Transport {
    private val client = OkHttpClient.Builder()
        .callTimeout(timeoutSeconds, TimeUnit.SECONDS)
        .connectTimeout(timeoutSeconds, TimeUnit.SECONDS)
        .readTimeout(timeoutSeconds, TimeUnit.SECONDS)
        .retryOnConnectionFailure(false)
        // The collector's origin is the only place a request goes: what may travel there was decided
        // when its address was accepted (CollectorEndpoint), and a redirect would leave that rule behind.
        .followRedirects(false)
        .followSslRedirects(false)
        // The collector speaks HTTP/1.0 and closes after each answer without saying so; a kept
        // connection would be a dead one on the next poll. No connection is kept idle.
        .connectionPool(ConnectionPool(0, 1, TimeUnit.MILLISECONDS))
        .cache(null)
        .build()

    override suspend fun send(request: HttpRequest): HttpResponse {
        val call = try {
            val builder = Request.Builder().url(request.url)
            request.headers.forEach { (name, value) -> builder.header(name, value) }
            builder.method(request.method, request.body?.toRequestBody(JSON))
            client.newCall(builder.build())
        } catch (error: IllegalArgumentException) {
            // OkHttp refuses a URL or a header value it cannot write (a port past 65535, a line break
            // in a credential) by throwing this. Nothing was sent: it is a request that could not be
            // made, which every caller already treats as [IOException].
            throw IOException("The request could not be made: ${error.message}", error)
        }
        return suspendCancellableCoroutine { continuation ->
            continuation.invokeOnCancellation { call.cancel() }
            call.enqueue(object : Callback {
                override fun onFailure(call: Call, e: IOException) {
                    continuation.resumeWithException(e)
                }

                override fun onResponse(call: Call, response: Response) {
                    try {
                        val answer = response.use {
                            HttpResponse(it.code, it.headers.toMap(), it.body?.bytes() ?: ByteArray(0))
                        }
                        continuation.resume(answer)
                    } catch (e: IOException) {
                        continuation.resumeWithException(e)
                    }
                }
            })
        }
    }

    private companion object {
        val JSON = "application/json".toMediaType()
    }
}
