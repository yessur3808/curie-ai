import Foundation
#if canImport(Security)
import Security
#endif

public protocol SecretStoring: Sendable {
    func save(secret: String, account: String) throws
    func load(account: String) throws -> String?
    func delete(account: String) throws
}

public enum KeychainError: Error, Equatable {
    case encodingFailed
    case osStatus(Int32)
}

/// macOS Keychain-backed store for the Curie local/Tailscale channel token.
/// Plaintext token files are never written.
public struct MacKeychainStore: SecretStoring {
    public let service: String

    public init(service: String = "ai.curie.companion.channel") {
        self.service = service
    }

    public func save(secret: String, account: String) throws {
        #if canImport(Security)
        guard let data = secret.data(using: .utf8) else {
            throw KeychainError.encodingFailed
        }
        try? delete(account: account)
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
            kSecValueData as String: data,
        ]
        let status = SecItemAdd(query as CFDictionary, nil)
        guard status == errSecSuccess else {
            throw KeychainError.osStatus(status)
        }
        #else
        throw KeychainError.osStatus(-1)
        #endif
    }

    public func load(account: String) throws -> String? {
        #if canImport(Security)
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecItemNotFound {
            return nil
        }
        guard status == errSecSuccess, let data = item as? Data else {
            throw KeychainError.osStatus(status)
        }
        return String(data: data, encoding: .utf8)
        #else
        return nil
        #endif
    }

    public func delete(account: String) throws {
        #if canImport(Security)
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        let status = SecItemDelete(query as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw KeychainError.osStatus(status)
        }
        #endif
    }
}

/// Pure in-memory store for automated tests without touching the host Keychain.
public final class InMemorySecretStore: SecretStoring, @unchecked Sendable {
    private let lock = NSLock()
    private var storage: [String: String] = [:]

    public init() {}

    public func save(secret: String, account: String) throws {
        lock.lock()
        defer { lock.unlock() }
        storage[account] = secret
    }

    public func load(account: String) throws -> String? {
        lock.lock()
        defer { lock.unlock() }
        return storage[account]
    }

    public func delete(account: String) throws {
        lock.lock()
        defer { lock.unlock() }
        storage.removeValue(forKey: account)
    }
}
