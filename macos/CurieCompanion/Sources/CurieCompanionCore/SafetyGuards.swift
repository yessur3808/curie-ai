import Foundation

public struct SensitiveInputVerdict: Equatable, Sendable {
    public let refused: Bool
    public let reason: String?
    public let message: String

    public init(refused: Bool, reason: String?, message: String) {
        self.refused = refused
        self.reason = reason
        self.message = message
    }
}

public enum SafetyGuards {
    /// Allowed endpoint hosts for authenticated Mac <-> yi-server channel:
    /// loopback (`127.0.0.1`, `localhost`, `::1`) or HTTPS Tailscale (`*.ts.net` or CGNAT `100.64.0.0/10`).
    public static func isAllowedChannelURL(_ url: URL) -> Bool {
        guard let scheme = url.scheme?.lowercased(),
              let host = url.host?.lowercased(),
              scheme == "http" || scheme == "https"
        else {
            return false
        }
        if host == "127.0.0.1" || host == "localhost" || host == "::1" {
            return true
        }
        guard scheme == "https" else {
            return false
        }
        if host.hasSuffix(".ts.net") {
            return true
        }
        return isTailscaleCGNATIPv4(host)
    }

    private static func isTailscaleCGNATIPv4(_ host: String) -> Bool {
        let parts = host.split(separator: ".").compactMap { Int($0) }
        guard parts.count == 4, parts.allSatisfy({ $0 >= 0 && $0 <= 255 }) else {
            return false
        }
        return parts[0] == 100 && parts[1] >= 64 && parts[1] <= 127
    }

    public static func isLikelyPaymentCard(_ text: String) -> Bool {
        guard let regex = try? NSRegularExpression(pattern: "(?:\\d[ -]*?){13,19}") else {
            return false
        }
        let range = NSRange(text.startIndex..., in: text)
        for match in regex.matches(in: text, range: range) {
            guard let swiftRange = Range(match.range, in: text) else { continue }
            let digits = text[swiftRange].compactMap { $0.wholeNumberValue }
            guard digits.count >= 13 && digits.count <= 19 else { continue }
            var sum = 0
            var doubleDigit = false
            for digit in digits.reversed() {
                var val = digit
                if doubleDigit {
                    val *= 2
                    if val > 9 { val -= 9 }
                }
                sum += val
                doubleDigit.toggle()
            }
            if sum % 10 == 0 {
                return true
            }
        }
        return false
    }

    /// Hard refusal for passwords, payment cards, CVV, MFA/OTP codes, private keys, and AXSecureTextField.
    public static func inspectPilotInput(
        text: String,
        targetRole: String,
        targetLabel: String = ""
    ) -> SensitiveInputVerdict {
        let lowerRole = targetRole.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if lowerRole.contains("secure") || lowerRole == "axsecuretextfield" {
            return SensitiveInputVerdict(
                refused: true,
                reason: "secure_text_field",
                message: "Refused: Pilot will never type into macOS secure/password fields (AXSecureTextField)."
            )
        }
        if isLikelyPaymentCard(text) {
            return SensitiveInputVerdict(
                refused: true,
                reason: "payment_card_luhn",
                message: "Refused: Pilot will never type payment card numbers."
            )
        }
        let combined = "\(targetLabel) \(text)"
        let rules: [(String, String)] = [
            ("password_field", #"\b(password|passwd|passphrase|pin\s*code|secret\s*key|login\s*code)\b"#),
            ("cvv_or_security_code", #"\b(cvv|cvc|security\s*code|card\s*verification)\b"#),
            ("otp_or_mfa", #"\b(2fa|mfa|otp|one[- ]time\s*(?:code|password)|authenticator\s*code)\b"#),
            ("private_key_or_token", #"(-----BEGIN [A-Z ]*PRIVATE KEY-----|sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|nvapi-[A-Za-z0-9_-]{16,})"#),
        ]
        for (reason, pattern) in rules {
            if combined.range(of: pattern, options: [.regularExpression, .caseInsensitive]) != nil {
                return SensitiveInputVerdict(
                    refused: true,
                    reason: reason,
                    message: "Refused: sensitive input blocked (\(reason.replacingOccurrences(of: "_", with: " ")))."
                )
            }
        }
        return SensitiveInputVerdict(
            refused: false,
            reason: nil,
            message: "Input passed sensitive-field screen."
        )
    }

    public static func previewPrivacyRoute(
        prompt: String,
        privateContextDomains: Set<String>,
        config: CloudFastLaneConfig
    ) -> CloudDisclosure {
        if config.killSwitch {
            return CloudDisclosure(
                route: "local",
                provider: "Curie Local Runtime",
                model: "local GGUF",
                fallbackReason: "Cloud Fast Lane kill switch is active."
            )
        }
        guard config.enabled else {
            return CloudDisclosure(
                route: "local",
                provider: "Curie Local Runtime",
                model: "local GGUF",
                fallbackReason: "Cloud Fast Lane defaults OFF."
            )
        }
        var blocked = privateContextDomains
        let patterns: [(String, String)] = [
            ("memory", #"\b(remember|my\s+memory|what\s+do\s+you\s+know\s+about\s+me)\b"#),
            ("email", #"\b(email|gmail|inbox|draft\s+to)\b"#),
            ("calendar", #"\b(calendar|meeting|schedule|appointment|agenda)\b"#),
            ("files", #"\b(file|folder|desktop|documents|repo|codebase)\b"#),
            ("secrets", #"\b(password|token|api\s*key|secret|vault|credential)\b"#),
            ("personal_data", #"\b(ssn|passport|bank|schwab|portfolio|credit\s*card|medical)\b"#),
            ("tool_evidence", #"\b(tool\s+output|screenshot|pilot|accessibility\s+tree)\b"#),
        ]
        for (domain, pattern) in patterns {
            if prompt.range(of: pattern, options: [.regularExpression, .caseInsensitive]) != nil {
                blocked.insert(domain)
            }
        }
        if !blocked.isEmpty {
            let sorted = blocked.sorted().joined(separator: ", ")
            return CloudDisclosure(
                route: "local",
                provider: "Curie Local Runtime",
                model: "local GGUF",
                fallbackReason: "Privacy router kept turn local (\(sorted) never leave host)."
            )
        }
        guard let provider = config.selectedProviders.sorted(by: { $0.rawValue < $1.rawValue }).first else {
            return CloudDisclosure(
                route: "local",
                provider: "Curie Local Runtime",
                model: "local GGUF",
                fallbackReason: "No free cloud provider opted in."
            )
        }
        if config.rateLimited {
            return CloudDisclosure(
                route: "local_fallback",
                provider: "Curie Local Runtime",
                model: "local GGUF",
                fallbackReason: "\(provider.displayName) rate-limited; fell back to local model."
            )
        }
        return CloudDisclosure(
            route: "cloud_fast_lane",
            provider: provider.displayName,
            model: provider.modelIdentifier,
            fallbackReason: nil
        )
    }
}
