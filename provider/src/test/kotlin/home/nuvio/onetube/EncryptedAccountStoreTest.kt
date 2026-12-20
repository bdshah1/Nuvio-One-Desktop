package home.nuvio.onetube

import org.junit.jupiter.api.Test
import org.junit.jupiter.api.AfterEach
import org.junit.jupiter.api.io.TempDir
import java.nio.file.Files
import java.nio.file.Path
import java.util.UUID
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNull

class EncryptedAccountStoreTest {
    private val key = ByteArray(32) { (it + 1).toByte() }
    private val owner = AccountOwnerKey(UUID.randomUUID(), 1, UUID.randomUUID())
    private val other = AccountOwnerKey(UUID.randomUUID(), 1, UUID.randomUUID())
    private val identity = AccountIdentity("yt-primary:subject_123456789012345678901", "Fixture identity", null, null)
    private val grant = StoredAccountGrant(AccountTokens("dummy-access", "dummy-refresh", 12345, "123456789012345678901",
        DeviceConfig("fixture.apps.googleusercontent.com", "dummy-client-secret")), identity, 1000)
    private val openedStores = mutableListOf<EncryptedAccountStore>()
    @AfterEach fun closeStores() { openedStores.forEach { it.close() } }
    private fun openStore(dir: Path, bytes: ByteArray = key) = EncryptedAccountStore(dir, bytes).also(openedStores::add)

    @Test fun storesOnlyCiphertextAuthenticatesOwnerAndAtomicallyRotates(@TempDir dir: Path) {
        var store = openStore(dir)
        store.save(owner, grant)
        val originalFile = record(dir)
        val bytes = Files.readAllBytes(originalFile)
        assertFalse(bytes.decodeToString().contains("dummy-refresh"))
        assertFalse(bytes.decodeToString().contains("dummy-client-secret"))
        assertFalse(bytes.decodeToString().contains("Fixture identity"))
        assertFalse(originalFile.fileName.toString().contains(owner.profile.toString()))
        assertEquals(grant, store.load(owner))
        assertFailsWith<IllegalStateException> { EncryptedAccountStore(dir, key) }
        assertNull(store.load(other))

        // A ciphertext copied to another record path cannot be decrypted,
        // even under the same key; AAD binds every owner component.
        store.save(other, grant)
        val otherFile = Files.list(dir).use { it.filter { p -> p != originalFile && p.fileName.toString().endsWith(".grant") }.findFirst().orElseThrow() }
        Files.write(otherFile, bytes)
        assertEquals(409, assertFailsWith<EngineException> { store.load(other) }.status)
        store.delete(other)

        val rotated = grant.copy(tokens = grant.tokens.copy(refresh = "dummy-rotated"))
        store.save(owner, rotated)
        assertEquals(rotated, store.load(owner))
        assertFailsWith<EngineException> { store.save(owner, rotated.copy(tokens = rotated.tokens.copy(refresh = null))) }
        assertEquals(rotated, store.load(owner))
        assertEquals(1L, Files.list(dir).use { it.filter { p -> p.fileName.toString().endsWith(".grant") }.count() })
        store.close()
        openStore(dir, ByteArray(32)).use { incorrect -> assertFailsWith<EngineException> { incorrect.load(owner) } }
        store = openStore(dir)
        val tampered = Files.readAllBytes(originalFile)
        tampered[tampered.lastIndex] = (tampered.last().toInt() xor 1).toByte()
        Files.write(originalFile, tampered)
        assertFailsWith<EngineException> { store.load(owner) }
        store.delete(owner)
        assertNull(store.load(owner))
    }

    @Test fun replacementClearsOnlyPreviousImmutableProfileInVerifiedSlot(@TempDir dir: Path) {
        val store = openStore(dir)
        store.save(owner, grant)
        store.save(other, grant)
        val newProfile = owner.copy(profile = UUID.randomUUID())
        store.deleteReplacedProfiles(newProfile)
        assertNull(store.load(owner))
        assertEquals(grant, store.load(other))
    }

    private fun record(dir: Path): Path = Files.list(dir).use { it.filter { p -> p.fileName.toString().endsWith(".grant") }.findFirst().orElseThrow() }
}
