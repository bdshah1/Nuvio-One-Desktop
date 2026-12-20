package home.nuvio.onetube

import com.google.gson.Gson
import java.nio.ByteBuffer
import java.nio.channels.FileChannel
import java.nio.file.Files
import java.nio.file.LinkOption
import java.nio.file.Path
import java.nio.file.StandardCopyOption
import java.nio.file.StandardOpenOption
import java.nio.file.attribute.PosixFilePermissions
import java.security.MessageDigest
import java.security.SecureRandom
import javax.crypto.Cipher
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec

internal data class StoredAccountGrant(val tokens: AccountTokens, val identity: AccountIdentity, val linkRevision: Long,
                                      val linked: Boolean = false, val historyConsent: Boolean = false) {
    override fun toString() = "StoredAccountGrant(redacted)"
}

/** A single-replica, one-record-per-profile store. Only an owner-verified service may access it. */
internal class EncryptedAccountStore(directory: Path, keyBytes: ByteArray) : AutoCloseable {
    private companion object {
        const val VERSION: Byte = 2
        const val NONCE_BYTES = 12
        const val KEY_ID_BYTES = 16
        const val IDENTITY_DIGEST_BYTES = 32
        const val HEADER_BYTES = 1 + KEY_ID_BYTES + IDENTITY_DIGEST_BYTES + NONCE_BYTES
        const val MAX_RECORD_BYTES = 128 * 1024
    }

    init { require(keyBytes.size == 32) }
    private val root = directory.toAbsolutePath().normalize().also {
        Files.createDirectories(it)
        require(Files.isDirectory(it, LinkOption.NOFOLLOW_LINKS) && !Files.isSymbolicLink(it))
    }.toRealPath()
    private val key = SecretKeySpec(keyBytes.copyOf(), "AES")
    private val keyId = digest(keyBytes).copyOf(KEY_ID_BYTES)
    private val random = SecureRandom()
    private val gson = Gson()
    private val lockChannel = FileChannel.open(root.resolve(".account-store.lock"), StandardOpenOption.CREATE,
        StandardOpenOption.WRITE, LinkOption.NOFOLLOW_LINKS)
    private val exclusiveLock = try { requireNotNull(lockChannel.tryLock()) }
        catch (_: Exception) { lockChannel.close(); throw IllegalStateException("Account store is already in use") }

    override fun close() {
        if (exclusiveLock.isValid) exclusiveLock.release()
        lockChannel.close()
    }

    fun load(owner: AccountOwnerKey): StoredAccountGrant? = protected {
        val file = path(owner)
        if (!Files.exists(file, LinkOption.NOFOLLOW_LINKS)) return@protected null
        require(Files.isRegularFile(file, LinkOption.NOFOLLOW_LINKS))
        val bytes = Files.newInputStream(file, LinkOption.NOFOLLOW_LINKS).use { it.readNBytes(MAX_RECORD_BYTES + 1) }
        require(bytes.size in HEADER_BYTES + 16..MAX_RECORD_BYTES)
        val header = ByteBuffer.wrap(bytes, 0, HEADER_BYTES)
        require(header.get() == VERSION)
        val recordKeyId = ByteArray(KEY_ID_BYTES).also(header::get)
        require(MessageDigest.isEqual(recordKeyId, keyId))
        val identityDigest = ByteArray(IDENTITY_DIGEST_BYTES).also(header::get)
        val nonce = ByteArray(NONCE_BYTES).also(header::get)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, nonce))
        cipher.updateAAD(aad(owner, identityDigest))
        val clear = cipher.doFinal(bytes, HEADER_BYTES, bytes.size - HEADER_BYTES)
        try {
            gson.fromJson(clear.decodeToString(), StoredAccountGrant::class.java).also {
                require(valid(it))
                require(MessageDigest.isEqual(digest(it.identity.id.toByteArray()), identityDigest))
            }
        } finally { clear.fill(0) }
    }

    fun save(owner: AccountOwnerKey, grant: StoredAccountGrant) = protected {
        require(valid(grant))
        val identityDigest = digest(grant.identity.id.toByteArray())
        val nonce = ByteArray(NONCE_BYTES).also(random::nextBytes)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, key, GCMParameterSpec(128, nonce))
        cipher.updateAAD(aad(owner, identityDigest))
        val clear = gson.toJson(grant).toByteArray()
        val encrypted = try { cipher.doFinal(clear) } finally { clear.fill(0) }
        val bytes = ByteBuffer.allocate(HEADER_BYTES + encrypted.size)
            .put(VERSION).put(keyId).put(identityDigest).put(nonce).put(encrypted).flip()
        require(bytes.remaining() <= MAX_RECORD_BYTES)
        val temp = createTemp()
        try {
            FileChannel.open(temp, StandardOpenOption.WRITE).use { channel ->
                while (bytes.hasRemaining()) channel.write(bytes)
                channel.force(true)
            }
            // Do not fall back to a partial/non-atomic overwrite.
            Files.move(temp, path(owner), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
            syncDirectory()
        } finally { Files.deleteIfExists(temp) }
        Unit
    }

    fun delete(owner: AccountOwnerKey) = protected {
        if (Files.deleteIfExists(path(owner))) syncDirectory()
    }

    fun deleteReplacedProfiles(owner: AccountOwnerKey) = protected {
        val prefix = slotPrefix(owner)
        val expected = path(owner)
        var removed = false
        Files.list(root).use { files ->
            files.filter { p ->
                p != expected && p.fileName.toString().matches(Regex("${prefix}-[a-f0-9]{64}\\.grant"))
            }.forEach { if (Files.deleteIfExists(it)) removed = true }
        }
        if (removed) syncDirectory()
    }

    private fun createTemp(): Path = if (Files.getFileStore(root).supportsFileAttributeView("posix"))
        Files.createTempFile(root, ".onetube-", ".tmp", PosixFilePermissions.asFileAttribute(PosixFilePermissions.fromString("rw-------")))
        else Files.createTempFile(root, ".onetube-", ".tmp")

    private fun syncDirectory() {
        // Directory fsync is available on Linux and some other filesystems.
        // The data record itself was forced before the atomic move on every OS.
        runCatching { FileChannel.open(root, StandardOpenOption.READ).use { it.force(true) } }
    }

    private fun slotPrefix(owner: AccountOwnerKey) = digest("${owner.user}/${owner.slot}".toByteArray()).hex()
    private fun path(owner: AccountOwnerKey) = root.resolve("${slotPrefix(owner)}-${digest(owner.profile.toString().toByteArray()).hex()}.grant")
    private fun aad(owner: AccountOwnerKey, identityDigest: ByteArray): ByteArray =
        "onetube-account-store/${VERSION}/${keyId.hex()}/${owner.user}/${owner.slot}/${owner.profile}/${identityDigest.hex()}".toByteArray()

    private fun digest(bytes: ByteArray): ByteArray = MessageDigest.getInstance("SHA-256").digest(bytes)
    private fun ByteArray.hex() = joinToString("") { "%02x".format(it.toInt() and 255) }

    private fun valid(grant: StoredAccountGrant): Boolean {
        val tokens = grant.tokens
        val identity = grant.identity
        val verified = if (identity.channelPageId != null)
            validPageId(identity.channelPageId) && identity.id == "yt-page:${identity.channelPageId}"
        else tokens.subject?.let { validSubject(it) && identity.id == "yt-primary:subject_$it" } == true
        return verified && identity.name.isNotBlank() && identity.name.length <= 250 &&
            (identity.avatar == null || safeAccountThumbnail(identity.avatar) == identity.avatar) &&
            printableToken(tokens.access, 16384) && tokens.refresh?.let { printableToken(it, 16384) } == true &&
            printableToken(tokens.configuration.clientId, 512) && printableToken(tokens.configuration.clientSecret, 512) &&
            tokens.expiresAt > 0 && grant.linkRevision >= 0
    }

    private fun <T> protected(block: () -> T): T = try {
        require(exclusiveLock.isValid)
        block()
    }
    catch (_: Exception) { throw EngineException(409, "account_store_unavailable") }
}
