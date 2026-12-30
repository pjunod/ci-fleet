package tv.plurx.cifleet.core.net

import java.io.IOException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.serialization.KSerializer
import kotlinx.serialization.SerializationException
import kotlinx.serialization.serializer
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.FleetJson

/** One answer from the collector, with the two instants that date it. */
data class Reading<Value>(
    val value: Value,
    /** The collector's clock when it answered (`X-CI-Fleet-Now`). */
    val now: Long? = null,
    /** When the collector built what it reduced the value from (`X-CI-Fleet-Generated`). */
    val generated: Long? = null,
    /** The collector answered 304: the value is the one already held. */
    val unchanged: Boolean = false,
)

/** Reads from one collector. Reads carry no credential. */
class CollectorClient(val endpoint: CollectorEndpoint, private val transport: Transport = OkHttpTransport()) {
    private class Held(val tag: String, val value: Any, val type: String, val generated: Long?)

    private val lock = Mutex()
    private val held = mutableMapOf<String, Held>()

    /** What needs a person now. `actor` narrows the in-flight controls to one operator's. */
    suspend fun attention(actor: String? = null): Reading<Attention> {
        val query = actor?.let { listOf("actor" to it) } ?: emptyList()
        val reading = get(endpoint.url("/api/attention", query), Attention.serializer())
        return reading.copy(generated = reading.generated ?: reading.value.generated)
    }

    /** Any JSON read the collector serves, by its path. */
    suspend inline fun <reified Value : Any> read(path: String, query: List<Pair<String, String>> = emptyList()): Reading<Value> =
        read(path, query, serializer<Value>())

    suspend fun <Value : Any> read(path: String, query: List<Pair<String, String>>, serializer: KSerializer<Value>): Reading<Value> =
        get(endpoint.url(path, query), serializer)

    /**
     * A JSON read with a validator: a 304 returns the value already held, dated by the new answer.
     *
     * @throws CollectorError
     */
    @Suppress("UNCHECKED_CAST")
    internal suspend fun <Value : Any> get(url: String, serializer: KSerializer<Value>): Reading<Value> {
        val type = serializer.descriptor.serialName
        val cached = lock.withLock { held[url] }?.takeIf { it.type == type }
        val headers = buildMap {
            put("Accept", "application/json")
            if (cached != null) put("If-None-Match", cached.tag)
        }
        val response = try {
            transport.send(HttpRequest("GET", url, headers))
        } catch (error: IOException) {
            throw CollectorError.of(error, endpoint.host)
        }
        val now = response.header("X-CI-Fleet-Now")?.toLongOrNull()
        val generated = response.header("X-CI-Fleet-Generated")?.toLongOrNull()
        when (response.status) {
            304 -> {
                if (cached == null) throw CollectorError.Status(304)
                lock.withLock { held[url] = Held(cached.tag, cached.value, type, generated ?: cached.generated) }
                return Reading(cached.value as Value, now, generated ?: cached.generated, unchanged = true)
            }
            200 -> {
                // The snapshot is large; it is not decoded on the thread that draws.
                val value = try {
                    withContext(Dispatchers.Default) { FleetJson.decodeFromString(serializer, response.body.decodeToString()) }
                } catch (error: SerializationException) {
                    throw CollectorError.Undecodable(error.message ?: "undecodable")
                } catch (error: IllegalArgumentException) {
                    throw CollectorError.Undecodable(error.message ?: "undecodable")
                }
                val tag = response.header("ETag")
                lock.withLock { if (tag != null) held[url] = Held(tag, value, type, generated) else held.remove(url) }
                return Reading(value, now, generated, unchanged = false)
            }
            404 -> throw CollectorError.NotServed
            else -> throw CollectorError.Status(response.status)
        }
    }
}
