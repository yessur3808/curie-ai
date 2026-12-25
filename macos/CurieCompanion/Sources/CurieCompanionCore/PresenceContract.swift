import Foundation

/// All 7 canonical presence states shared with Curie's Web HUD & backend contract.
public enum PresenceState: String, Codable, CaseIterable, Sendable {
    case idle
    case listening
    case thinking
    case speaking
    case toolRunning = "tool_running"
    case approvalNeeded = "approval_needed"
    case error

    public var displayLabel: String {
        switch self {
        case .idle: return "Idle"
        case .listening: return "Listening"
        case .thinking: return "Thinking"
        case .speaking: return "Speaking"
        case .toolRunning: return "Tool Running"
        case .approvalNeeded: return "Approval Needed"
        case .error: return "Error"
        }
    }

    /// Idle and Error perform zero background animation to eliminate idle GPU/CPU burn.
    public var animatesWhenMotionEnabled: Bool {
        switch self {
        case .idle, .error:
            return false
        case .listening, .thinking, .speaking, .toolRunning, .approvalNeeded:
            return true
        }
    }
}

/// Feature flags strictly default to OFF on fresh install.
public struct PresenceFeatureFlags: Codable, Equatable, Sendable {
    public var wakeListening: Bool
    public var pilotEnabled: Bool
    public var cloudFastLane: Bool

    public init(
        wakeListening: Bool = false,
        pilotEnabled: Bool = false,
        cloudFastLane: Bool = false
    ) {
        self.wakeListening = wakeListening
        self.pilotEnabled = pilotEnabled
        self.cloudFastLane = cloudFastLane
    }

    enum CodingKeys: String, CodingKey {
        case wakeListening = "wake_listening"
        case pilotEnabled = "pilot_enabled"
        case cloudFastLane = "cloud_fast_lane"
    }
}

public struct TranscriptItem: Identifiable, Codable, Equatable, Sendable {
    public let id: String
    public let speaker: String
    public let text: String
    public let timestamp: Date
    public let route: String
    public let model: String

    public init(
        id: String = UUID().uuidString,
        speaker: String,
        text: String,
        timestamp: Date = Date(),
        route: String = "local",
        model: String = "local GGUF"
    ) {
        self.id = id
        self.speaker = speaker
        self.text = text
        self.timestamp = timestamp
        self.route = route
        self.model = model
    }
}

public struct PilotActionStep: Identifiable, Codable, Equatable, Sendable {
    public let id: Int
    public let action: String
    public let targetRole: String
    public let targetLabel: String
    public let detail: String
    public let mutating: Bool
    public let textPayload: String?

    public init(
        id: Int,
        action: String,
        targetRole: String,
        targetLabel: String,
        detail: String,
        mutating: Bool,
        textPayload: String? = nil
    ) {
        self.id = id
        self.action = action
        self.targetRole = targetRole
        self.targetLabel = targetLabel
        self.detail = detail
        self.mutating = mutating
        self.textPayload = textPayload
    }
}

public enum PilotPlanStatus: String, Codable, Sendable {
    case pendingApproval = "pending_approval"
    case completedDryRun = "completed_dry_run"
    case executed
    case denied
    case refusedSensitive = "refused_sensitive"
    case abortedEmergencyStop = "aborted_emergency_stop"
}

public struct PilotActionPlan: Identifiable, Codable, Equatable, Sendable {
    public let id: String
    public let previewId: String
    public let payloadHash: String
    public let title: String
    public let appName: String
    public let usesVision: Bool
    public let requiresApproval: Bool
    public let steps: [PilotActionStep]
    public var status: PilotPlanStatus

    public init(
        id: String,
        previewId: String,
        payloadHash: String,
        title: String,
        appName: String,
        usesVision: Bool = false,
        requiresApproval: Bool = true,
        steps: [PilotActionStep],
        status: PilotPlanStatus = .pendingApproval
    ) {
        self.id = id
        self.previewId = previewId
        self.payloadHash = payloadHash
        self.title = title
        self.appName = appName
        self.usesVision = usesVision
        self.requiresApproval = requiresApproval
        self.steps = steps
        self.status = status
    }
}

public struct PilotAuditEntry: Identifiable, Codable, Equatable, Sendable {
    public let id: String
    public let timestamp: Date
    public let event: String
    public let outcome: String
    public let detail: String

    public init(
        id: String = UUID().uuidString,
        timestamp: Date = Date(),
        event: String,
        outcome: String,
        detail: String
    ) {
        self.id = id
        self.timestamp = timestamp
        self.event = event
        self.outcome = outcome
        self.detail = detail
    }
}

public enum FreeCloudProvider: String, Codable, CaseIterable, Sendable {
    case nvidiaNim = "nvidia_nim"
    case openrouter = "openrouter"

    public var displayName: String {
        switch self {
        case .nvidiaNim: return "NVIDIA Nemotron (Free)"
        case .openrouter: return "OpenRouter Free Models"
        }
    }

    public var modelIdentifier: String {
        switch self {
        case .nvidiaNim: return "nvidia/llama-3.3-nemotron-super-49b-v1:free"
        case .openrouter: return "openrouter/free"
        }
    }
}

public struct CloudFastLaneConfig: Codable, Equatable, Sendable {
    public var enabled: Bool
    public var killSwitch: Bool
    public var selectedProviders: Set<FreeCloudProvider>
    public var rateLimited: Bool

    public init(
        enabled: Bool = false,
        killSwitch: Bool = false,
        selectedProviders: Set<FreeCloudProvider> = [],
        rateLimited: Bool = false
    ) {
        self.enabled = enabled
        self.killSwitch = killSwitch
        self.selectedProviders = selectedProviders
        self.rateLimited = rateLimited
    }
}

public struct CloudDisclosure: Codable, Equatable, Sendable {
    public let route: String
    public let provider: String
    public let model: String
    public let fallbackReason: String?
    public let disclosedAt: Date

    public init(
        route: String = "local",
        provider: String = "Curie Local Runtime",
        model: String = "local GGUF",
        fallbackReason: String? = nil,
        disclosedAt: Date = Date()
    ) {
        self.route = route
        self.provider = provider
        self.model = model
        self.fallbackReason = fallbackReason
        self.disclosedAt = disclosedAt
    }
}
