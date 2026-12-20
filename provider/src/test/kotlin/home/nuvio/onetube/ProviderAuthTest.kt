package home.nuvio.onetube

import com.google.gson.JsonParser
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith

class ProviderAuthTest {
    @Test
    fun guestBrowsingCannotRequestNativeStreamsOrAccountOperations() {
        assertEquals("guest:local-device/1", verifiedGuestOwner("local-device", 1, "home"))
        assertEquals("guest:local-device/1", verifiedGuestOwner("local-device", 1, "search"))
        assertEquals(403, assertFailsWith<EngineException> { verifiedGuestOwner("local-device", 1, "resolve") }.status)
        assertEquals(403, assertFailsWith<EngineException> { verifiedGuestOwner("local-device", 1, "segments") }.status)
        assertEquals(400, assertFailsWith<EngineException> { verifiedGuestOwner("../untrusted", 1, "home") }.status)
    }

    @Test
    fun acceptsOnlyAnExistingUnlockedProfile() {
        val user = JsonParser.parseString("""{"id":"owner"}""").asJsonObject
        val profiles = JsonParser.parseString("""[{"profile_index":1,"pin_enabled":false},{"profile_index":2,"pin_enabled":true},{"profile_index":3}]""").asJsonArray
        assertEquals("owner/1", verifiedOwner(user, profiles, 1))
        assertEquals(403, assertFailsWith<EngineException> { verifiedOwner(user, profiles, 2) }.status)
        assertEquals(403, assertFailsWith<EngineException> { verifiedOwner(user, profiles, 3) }.status)
        assertEquals(403, assertFailsWith<EngineException> { verifiedOwner(user, profiles, 4) }.status)
        assertEquals(400, assertFailsWith<EngineException> { verifiedOwner(user, profiles, 0) }.status)
    }
}
