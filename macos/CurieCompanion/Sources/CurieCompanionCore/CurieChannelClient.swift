import Foundation

public enum AdapterConnectionMode: String, Sendable {
    case live
    case mockDryRun = "mock_dry_run"
}

public enum ChannelClientError: Error, Equatable {
    case untrustedEndpoint(String)
    case missingAuthToken
    case unexpectedStatus(Int)
}

/// Authenticated client connecting the Mac Companion to Curie on yi-server
/// over local loopback or HTTPS Tailscale. Falls back transparently to mock/dry-run
/// without faking live server connectivity.
public final class CurieChannelClient: @unchecked Sendable {
    public static let tokenAccount = "curie-tailscale-bearer-token"

    public private(set) var baseURL: URL?
    public private(set) var mode: AdapterConnectionMode = .mockDryRun
    private let secretStore: SecretStoring
    private let session: URLSession

    public init(
        baseURL: URL? = nil,
        secretStore: SecretStoring = MacKeychainStore(),
        session: URLSession = .shared
    ) throws {
        if let url = baseURL {
            guard SafetyGuards.isAllowedChannelURL(url) else {
                throw ChannelClientError.untrustedEndpoint(url.absoluteString)
            }
            self.baseURL = url
        }
        self.secretStore = secretStore
        self.session = session
    }

    public func configureEndpoint(_ url: URL) throws {
        guard SafetyGuards.isAllowedChannelURL(url) else {
            throw ChannelClientError.untrustedEndpoint(url.absoluteString)
        }
        self.baseURL = url
    }

    public func saveBearerToken(_ token: String) throws {
        let trimmed = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw ChannelClientError.missingAuthToken
        }
        try secretStore.save(secret: trimmed, account: Self.tokenAccount)
    }

    public func hasConfiguredToken() -> Bool {
        (try? secretStore.load(account: Self.tokenAccount))?.isEmpty == false
    }

    public func buildAuthorizedRequest(path: String, method: String = "GET", body: Data? = nil) throws -> URLRequest {
        guard let root = baseURL else {
            throw ChannelClientError.untrustedEndpoint("no_endpoint_configured")
        }
        guard SafetyGuards.isAllowedChannelURL(root) else {
            throw ChannelClientError.untrustedEndpoint(root.absoluteString)
        }
        let endpoint = root.appendingPathComponent(path.trimmingCharacters(in: CharacterSet(charactersIn: "/")))
        var request = URLRequest(url: endpoint)
        request.httpMethod = method
        request.timeoutInterval = 5.0
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if let token = try secretStore.load(account: Self.tokenAccount), !token.isEmpty {
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        } else {
            throw ChannelClientError.missingAuthToken
        }
        if let body {
            request.httpBody = body
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        return request
    }

    public func probeHealth() async -> AdapterConnectionMode {
        do {
            let req = try buildAuthorizedRequest(path: "/api/presence/state", method: "GET")
            let (_, response) = try await session.data(for: req)
            if let http = response as? HTTPURLResponse, (200 ..< 300).contains(http.statusCode) {
                mode = .live
                return .live
            }
        } catch {
            // Fall through cleanly to mock/dry-run mode.
        }
        mode = .mockDryRun
        return .mockDryRun
    }
}
