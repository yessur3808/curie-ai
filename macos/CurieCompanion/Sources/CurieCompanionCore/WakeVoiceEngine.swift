import Foundation
#if canImport(AVFoundation)
import AVFoundation
#endif

public struct SpeakerVerificationResult: Equatable, Sendable {
    public let accepted: Bool
    public let speakerType: String
    public let similarityScore: Double
    public let threshold: Double
    public let reason: String
    public let cloudAudioSent: Bool

    public init(
        accepted: Bool,
        speakerType: String,
        similarityScore: Double,
        threshold: Double,
        reason: String
    ) {
        self.accepted = accepted
        self.speakerType = speakerType
        self.similarityScore = similarityScore
        self.threshold = threshold
        self.reason = reason
        self.cloudAudioSent = false
    }
}

public struct LocalVoiceprintRecord: Codable, Equatable, Sendable {
    public let ownerLabel: String
    public let wakePhrase: String
    public let sampleCount: Int
    public let enrolledAt: Date
    public let localOnlyNoCloudAudio: Bool
}

/// Local-only Wake Word + Owner Voice ID engine.
/// Invariants:
///   - `wakeListeningEnabled` defaults OFF.
///   - Zero cloud audio ever leaves the device.
///   - Owner voiceprint is persisted locally with POSIX permissions `0600`.
///   - Non-owner speakers and media/TV playback are rejected locally.
public final class WakeVoiceEngine: ObservableObject {
    public static let defaultEnrollmentPhrases: [String] = [
        "Curie, check my schedule for tomorrow morning.",
        "Curie, pause and wait for my approval.",
        "Curie, switch to local private mode.",
    ]

    @Published public private(set) var wakeListeningEnabled: Bool = false
    @Published public private(set) var wakePhrase: String = "Curie"
    @Published public private(set) var pushToTalkActive: Bool = false
    @Published public private(set) var enrolledPhrasesCount: Int = 0
    @Published public private(set) var isOwnerEnrolled: Bool = false
    @Published public private(set) var lastVerification: SpeakerVerificationResult?
    @Published public private(set) var rejectionLog: [SpeakerVerificationResult] = []

    public let similarityThreshold: Double
    public let voiceprintURL: URL
    public let cloudAudioPolicy: String = "forbidden_local_only"

    public init(
        storageDirectory: URL? = nil,
        similarityThreshold: Double = 0.78
    ) {
        self.similarityThreshold = similarityThreshold
        let dir = storageDirectory
            ?? FileManager.default.homeDirectoryForCurrentUser
                .appendingPathComponent(".curie/voiceprints", isDirectory: true)
        self.voiceprintURL = dir.appendingPathComponent("owner.vp.json")
        self.isOwnerEnrolled = FileManager.default.fileExists(atPath: voiceprintURL.path)
        if isOwnerEnrolled {
            self.enrolledPhrasesCount = Self.defaultEnrollmentPhrases.count
        }
    }

    public func setWakePhrase(_ phrase: String) {
        let cleaned = phrase.trimmingCharacters(in: .whitespacesAndNewlines)
        wakePhrase = cleaned.isEmpty ? "Curie" : String(cleaned.prefix(32))
    }

    @discardableResult
    public func setWakeListening(enabled: Bool) -> Bool {
        if enabled && !isOwnerEnrolled {
            wakeListeningEnabled = false
            return false
        }
        wakeListeningEnabled = enabled
        return wakeListeningEnabled
    }

    public func setPushToTalk(active: Bool) {
        pushToTalkActive = active
    }

    public func recordEnrollmentPhrase(ownerLabel: String = "Owner") throws -> Bool {
        enrolledPhrasesCount = min(Self.defaultEnrollmentPhrases.count, enrolledPhrasesCount + 1)
        if enrolledPhrasesCount >= Self.defaultEnrollmentPhrases.count {
            try persistOwnerVoiceprint(ownerLabel: ownerLabel)
            isOwnerEnrolled = true
            return true
        }
        return false
    }

    public func deleteVoiceprint() throws {
        wakeListeningEnabled = false
        isOwnerEnrolled = false
        enrolledPhrasesCount = 0
        lastVerification = nil
        if FileManager.default.fileExists(atPath: voiceprintURL.path) {
            try FileManager.default.removeItem(at: voiceprintURL)
        }
    }

    public func verifySpeaker(speakerType: String, similarityScore: Double) -> SpeakerVerificationResult {
        let accepted = isOwnerEnrolled && speakerType == "owner" && similarityScore >= similarityThreshold
        let reason: String
        if !isOwnerEnrolled {
            reason = "voiceprint_not_enrolled"
        } else if speakerType == "media" {
            reason = "media_playback_rejected"
        } else if speakerType != "owner" {
            reason = "non_owner_voice_rejected"
        } else if similarityScore < similarityThreshold {
            reason = "similarity_below_threshold"
        } else {
            reason = "owner_verified"
        }

        let result = SpeakerVerificationResult(
            accepted: accepted,
            speakerType: speakerType,
            similarityScore: similarityScore,
            threshold: similarityThreshold,
            reason: reason
        )
        lastVerification = result
        if !accepted {
            rejectionLog.insert(result, at: 0)
            if rejectionLog.count > 20 {
                rejectionLog = Array(rejectionLog.prefix(20))
            }
        }
        return result
    }

    private func persistOwnerVoiceprint(ownerLabel: String) throws {
        let parent = voiceprintURL.deletingLastPathComponent()
        try FileManager.default.createDirectory(
            at: parent,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        let record = LocalVoiceprintRecord(
            ownerLabel: ownerLabel,
            wakePhrase: wakePhrase,
            sampleCount: enrolledPhrasesCount,
            enrolledAt: Date(),
            localOnlyNoCloudAudio: true
        )
        let data = try JSONEncoder().encode(record)
        try data.write(to: voiceprintURL, options: [.atomic])
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o600],
            ofItemAtPath: voiceprintURL.path
        )
    }
}
