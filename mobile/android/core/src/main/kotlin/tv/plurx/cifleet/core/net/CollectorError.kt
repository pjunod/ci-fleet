package tv.plurx.cifleet.core.net

import java.io.IOException
import java.io.InterruptedIOException
import java.net.UnknownHostException
import java.security.cert.CertPathValidatorException
import java.security.cert.CertificateException
import java.security.cert.CertificateExpiredException
import java.security.cert.CertificateNotYetValidException
import javax.net.ssl.SSLException
import javax.net.ssl.SSLPeerUnverifiedException

/** Why a read did not produce a value. The cases are the ones the screens treat differently. */
sealed class CollectorError(message: String) : Exception(message) {
    /** No connection could be made: refused, no route, no such host, TLS failed. */
    data class Unreachable(val reason: String) : CollectorError(reason)

    /** The collector did not answer in time. */
    data object TimedOut : CollectorError("timed out") {
        private fun readResolve(): Any = TimedOut
    }

    /** This collector does not serve the route yet. */
    data object NotServed : CollectorError("not served") {
        private fun readResolve(): Any = NotServed
    }

    /** It answered with an error status. */
    data class Status(val status: Int) : CollectorError("status $status")

    /** It answered 200 with a body this app cannot read. */
    data class Undecodable(val reason: String) : CollectorError(reason)

    companion object {
        /** @param host the collector's name, for the sentence about a tailnet name that does not resolve. */
        fun of(error: IOException, host: String? = null): CollectorError = when (error) {
            is InterruptedIOException -> TimedOut
            else -> Unreachable(reason(error, host))
        }

        /**
         * Why no connection was made, where the platform's own sentence would mislead (it names a
         * Java class). Off the LAN the collector is a tailnet name with a renewed certificate
         * (docs/mobile/ACCESS.md), and the failures that path has are these: the certificate lapsed
         * or is not trusted, the port is not the HTTPS one, the tailnet is not connected. The words
         * are the iOS app's.
         */
        internal fun reason(error: IOException, host: String?): String {
            val causes = generateSequence<Throwable>(error) { it.cause }.take(8).toList()
            return when {
                causes.any { it is CertificateExpiredException || it is CertificateNotYetValidException } ->
                    "The collector's certificate has expired or is not valid yet."
                error is SSLPeerUnverifiedException || causes.any { it is CertPathValidatorException || it is CertificateException } ->
                    "The collector's certificate is not one this device trusts, or it is for another name."
                error is SSLException -> "No secure connection could be made. The address may not be the collector's HTTPS port."
                error is UnknownHostException && host != null && host.lowercase().endsWith(".ts.net") ->
                    "$host was not found. It is a tailnet name: is Tailscale connected on this device?"
                else -> error.message ?: error.javaClass.simpleName
            }
        }
    }
}
