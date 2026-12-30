package tv.plurx.cifleet.core.net

import java.net.URI
import java.net.URLEncoder

/**
 * The collector's origin, and what may travel to it.
 *
 * HTTPS is accepted anywhere. Plain HTTP is accepted only where the collector is on the operator's
 * own network: this device, a private LAN address, or a tailnet address (docs/mobile/PLAN.md D4).
 * It must be written as an address, or as `localhost` itself: any other name can resolve anywhere,
 * `fixture.localhost` included (a resolver need not keep `.localhost` on this device). Android's
 * network security configuration cannot say "these ranges", so it permits cleartext and this rule
 * is what decides.
 *
 * The host is a name of letters, digits, hyphens and dots, or an address, and nothing else: no
 * percent-escape and no character a parser could read two ways. The port is 1 to 65535. The iOS
 * type (`CollectorEndpoint.swift`) takes and refuses the same text.
 *
 * A token is narrower ([carriesToken]): the collector's own operator transport
 * (`_operator_transport`) takes one over TLS, from loopback or from a private LAN address, and
 * nowhere else, so nowhere else is one sent.
 */
class CollectorEndpoint private constructor(
    /** `https://fleet.example.ts.net:8443`: scheme, host and port, nothing after. */
    val base: String,
    /** How the origin is reached. */
    val reach: Reach,
) {
    enum class Reach {
        https,

        /** This device: the fixture behind `adb reverse`. */
        loopback,

        /** 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 or fc00::/7 over plain HTTP: the collector's LAN. */
        privateLAN,

        /** 100.64.0.0/10 over plain HTTP. The collector takes reads there and no token. */
        tailnet,
    }

    enum class Invalid { notAURL, needsHTTPS }

    class InvalidEndpoint(val reason: Invalid) : IllegalArgumentException(reason.name)

    /** The collector's name or address, without its port. */
    val host: String get() = URI(base).host?.removeSurrounding("[", "]") ?: ""

    /** Whether the operator's token may be sent to this origin: the collector's `_operator_transport`. */
    val carriesToken: Boolean get() = reach != Reach.tailnet

    fun url(path: String, query: List<Pair<String, String>> = emptyList()): String =
        base + path + if (query.isEmpty()) {
            ""
        } else {
            query.joinToString("&", prefix = "?") { (name, value) ->
                URLEncoder.encode(name, "UTF-8") + "=" + URLEncoder.encode(value, "UTF-8")
            }
        }

    override fun equals(other: Any?): Boolean = other is CollectorEndpoint && other.base == base
    override fun hashCode(): Int = base.hashCode()
    override fun toString(): String = base

    companion object {
        /** @throws InvalidEndpoint */
        fun parse(text: String): CollectorEndpoint {
            // An escape in an origin is never needed and is where two parsers disagree about the host.
            if (text.contains('%')) throw InvalidEndpoint(Invalid.notAURL)
            val uri = try {
                URI(text.trim())
            } catch (_: Exception) {
                throw InvalidEndpoint(Invalid.notAURL)
            }
            val scheme = uri.scheme?.lowercase()
            val host = uri.host?.lowercase()?.removeSurrounding("[", "]")
            val path = uri.rawPath ?: ""
            if (scheme == null || host.isNullOrEmpty() || !isHost(host) || uri.rawUserInfo != null || uri.rawQuery != null ||
                uri.rawFragment != null || !(path.isEmpty() || path == "/")
            ) {
                throw InvalidEndpoint(Invalid.notAURL)
            }
            // `URI` reads any run of digits as a port; a client then refuses the address, or wraps it.
            if (uri.port == 0 || uri.port > 65535) throw InvalidEndpoint(Invalid.notAURL)
            val reach = when (scheme) {
                "https" -> Reach.https
                "http" -> plain(host) ?: throw InvalidEndpoint(Invalid.needsHTTPS)
                else -> throw InvalidEndpoint(Invalid.notAURL)
            }
            val authority = (if (host.contains(":")) "[$host]" else host) + if (uri.port >= 0) ":${uri.port}" else ""
            return CollectorEndpoint("$scheme://$authority", reach)
        }

        /** How a host is reached over plain HTTP; null where plain HTTP is not accepted. */
        internal fun plain(host: String): Reach? {
            val name = host.lowercase().removeSurrounding("[", "]")
            if (isLoopback(name)) return Reach.loopback
            val v4 = octets(name)
            if (v4 != null) {
                return when {
                    v4[0] == 10 || (v4[0] == 172 && v4[1] in 16..31) || (v4[0] == 192 && v4[1] == 168) -> Reach.privateLAN
                    v4[0] == 100 && v4[1] in 64..127 -> Reach.tailnet
                    else -> null
                }
            }
            // fc00::/7, the unique local addresses: a first group of fc00 to fdff.
            val first = name.takeIf { it.contains(":") }?.substringBefore(":")?.toIntOrNull(16)
            return if (first != null && first in 0xfc00..0xfdff) Reach.privateLAN else null
        }

        /** This device, written so that no resolver is asked: `localhost`, 127.0.0.0/8 or `::1`. */
        fun isLoopback(host: String): Boolean {
            val name = host.lowercase().removeSurrounding("[", "]")
            if (name == "localhost" || name == "::1") return true
            return octets(name)?.get(0) == 127
        }

        /**
         * A host as an origin may name it, in lower case and without brackets: an IPv6 address
         * (hexadecimal groups, with a dotted tail allowed), or dot-separated labels of letters,
         * digits and inner hyphens, which a dotted IPv4 address also is.
         */
        internal fun isHost(name: String): Boolean {
            if (name.contains(':')) return name.all { it in '0'..'9' || it in 'a'..'f' || it == ':' || it == '.' }
            return name.length <= 253 && name.split(".").all { label ->
                label.length in 1..63 && label.all { it in 'a'..'z' || it in '0'..'9' || it == '-' } &&
                    !label.startsWith("-") && !label.endsWith("-")
            }
        }

        /** The four numbers of a dotted IPv4 address; null for anything else. */
        private fun octets(name: String): List<Int>? {
            val parts = name.split(".")
            if (parts.size != 4 || parts.any { it.isEmpty() || it.length > 3 || !it.all(Char::isDigit) }) return null
            return parts.map(String::toInt).takeIf { numbers -> numbers.all { it in 0..255 } }
        }
    }
}
