package tv.plurx.cifleet.core.model

import kotlin.math.floor
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive

/**
 * The one decoder everything uses. Unknown keys are ignored and a missing optional field is null, so a
 * collector that adds a field never breaks a shipped app; a removed or retyped required field fails.
 *
 * Any JSON value is a [JsonElement] (the Swift `JSONValue`): models use it for parts of a payload the
 * app shows as they are (evidence, coverage) or does not read yet, so those parts decode whatever the
 * collector adds.
 */
val FleetJson: Json = Json {
    ignoreUnknownKeys = true
    explicitNulls = false
}

/** The member of an object, or null when this is not an object or has no such key. */
operator fun JsonElement?.get(key: String): JsonElement? = (this as? JsonObject)?.get(key)

/** The text of a JSON string, null for any other kind of value. */
val JsonElement?.string: String?
    get() = (this as? JsonPrimitive)?.takeIf { it.isString }?.content

/** A JSON number as a whole number, null for any other kind of value or a number with a fraction. */
val JsonElement?.long: Long?
    get() {
        val primitive = (this as? JsonPrimitive)?.takeIf { !it.isString } ?: return null
        primitive.content.toLongOrNull()?.let { return it }
        val value = primitive.content.toDoubleOrNull() ?: return null
        return if (value.isFinite() && value == floor(value) && value >= Long.MIN_VALUE && value <= Long.MAX_VALUE) {
            value.toLong()
        } else {
            null
        }
    }

/** A JSON number as a double, null for any other kind of value. */
val JsonElement?.double: Double?
    get() = (this as? JsonPrimitive)?.takeIf { !it.isString }?.content?.toDoubleOrNull()

/** A JSON true or false, null for any other kind of value. */
val JsonElement?.bool: Boolean?
    get() = (this as? JsonPrimitive)?.takeIf { !it.isString }?.content?.let {
        when (it) {
            "true" -> true
            "false" -> false
            else -> null
        }
    }

/** The elements of a JSON array, null for any other kind of value. */
val JsonElement?.array: List<JsonElement>?
    get() = this as? JsonArray

/** The members of a JSON object, null for any other kind of value. */
val JsonElement?.obj: Map<String, JsonElement>?
    get() = this as? JsonObject
