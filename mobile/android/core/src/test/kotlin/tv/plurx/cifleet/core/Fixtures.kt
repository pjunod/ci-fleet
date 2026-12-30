package tv.plurx.cifleet.core

import java.io.File
import kotlinx.serialization.json.JsonObject
import tv.plurx.cifleet.core.model.FleetJson
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.long

/**
 * The contract fixtures (mobile/contract/fixtures), read from the folder named by the
 * `cifleet.fixtures` system property. The collector's own test keeps them current; these tests fail
 * when a field the apps need is gone or retyped.
 */
object Fixtures {
    val folder: File by lazy {
        val path = System.getProperty("cifleet.fixtures")
            ?: error("the system property cifleet.fixtures is not set")
        File(path).also { check(it.isDirectory) { "the contract fixtures are not at $path" } }
    }

    fun text(name: String): String = File(folder, "$name.json").readText()

    inline fun <reified T> decode(name: String): T = FleetJson.decodeFromString<T>(text(name))

    /** The scenario's pinned collector clock (index.json `now`). */
    fun now(): Long = FleetJson.parseToJsonElement(text("index"))["now"].long!!

    fun names(): List<String> =
        ((FleetJson.parseToJsonElement(text("index"))["fixtures"] as JsonObject).keys).sorted()
}
