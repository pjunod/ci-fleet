package tv.plurx.cifleet.core

import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue
import org.junit.Test
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.nav.Route

class DeeplinkTest {
    @Test
    fun aPathNamesADestinationWhatIsPushedOnItAndItsSegment() {
        assertEquals(Deeplink(Destination.fleet), Deeplink.parse("fleet"))
        assertEquals(Deeplink(Destination.fleet, listOf(Route.Host("host2"))), Deeplink.parse("fleet/host/host2"))
        assertEquals(
            Deeplink(Destination.now, listOf(Route.Incident("abc"), Route.Action("def"))),
            Deeplink.parse("now/incident/abc/action/def"),
        )
        assertEquals(Deeplink(Destination.jobs, listOf(Route.Job(81))), Deeplink.parse("jobs/job/81"))
        assertEquals(
            Deeplink(Destination.fleet, listOf(Route.Host("host2"), Route.Action("def"), Route.Journal("def"))),
            Deeplink.parse("fleet/host/host2/action/def/journal/def"),
        )
        assertEquals(Deeplink(Destination.more, listOf(Route.List(MoreList.capacity))), Deeplink.parse("more/capacity"))
        assertEquals(Deeplink(Destination.fleet, segment = "runners"), Deeplink.parse("fleet#runners"))
        assertEquals(
            MoreList.entries.map { listOf<Route>(Route.List(it)) },
            MoreList.entries.mapNotNull { Deeplink.parse("more/${it.raw}")?.path },
        )
    }

    @Test
    fun aLinkThatDoesNotParseOpensNothing() {
        for (junk in listOf("", "nowhere", "fleet/host", "jobs/job/x", "fleet/capacity", "now/thing/1")) {
            assertNull(Deeplink.parse(junk), junk)
        }
    }

    /** The same lists as `DeeplinkTests.testAnIDInALinkCannotReachAnotherPath` on iOS. */
    @Test
    fun anIDInALinkCannotReachAnotherPath() {
        for (id in listOf("host2", "52c9b76ae2e12a945b3a5a89cad3eb60", "api-store-01", "a.b_c-D", "x".repeat(128))) {
            assertTrue(Deeplink.isID(id), id)
            assertEquals(Deeplink(Destination.now, listOf(Route.Action(id))), Deeplink.parse("now/action/$id"), id)
        }
        // What an id is put into is a path the collector is asked for: nothing in a link may add to it.
        val junk = listOf(
            "..", "a..b", "%2e%2e", "a%2Fb", "a?x=1", "a&b", "a b", "a\\b", "a:b", "a;b", "a@b", "caf\u00e9", "a\nb", "x".repeat(129),
        )
        for (id in junk) {
            assertFalse(Deeplink.isID(id), id)
            for (kind in listOf("host", "incident", "action", "journal", "request")) {
                assertNull(Deeplink.parse("now/$kind/$id"), "$kind/$id")
                assertNull(Deeplink.parseUrl("cifleet://now/$kind/$id"), "$kind/$id")
            }
            for (route in listOf("incident", "action", "host", "request")) {
                assertNull(Deeplink.of(Attention.Target(route, id), Destination.now), "$route $id")
                assertNull(Deeplink.ofPush(Attention.Target(route, id)), "$route $id")
            }
        }
        assertFalse(Deeplink.isID(""))
        assertNull(Deeplink.parse("now/action/../../api/signout"))
        assertNull(Deeplink.parse("now/action/x/journal/.."), "every id of a path, not the first alone")
    }

    @Test
    fun anAttentionTargetOpensWhereItWasTapped() {
        assertEquals(
            Deeplink(Destination.now, listOf(Route.Incident("abc"))),
            Deeplink.of(Attention.Target(route = "incident", id = "abc"), Destination.now),
        )
        // Android differs from iOS here: iOS opens Coordination's root, Android the request's own screen.
        assertEquals(
            Deeplink(Destination.coordination, listOf(Route.Request("r"))),
            Deeplink.of(Attention.Target(route = "request", id = "r"), Destination.now),
            "a request is decided in Coordination",
        )
        assertNull(Deeplink.of(Attention.Target(route = "later", id = "x"), Destination.now))
    }
}
