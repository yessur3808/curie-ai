import XCTest
@testable import CurieCompanionCore

final class CurieCompanionCoreTests: XCTestCase {
    func testFeatureFlagsDefaultOff() {
        let flags = PresenceFeatureFlags()
        XCTAssertFalse(flags.wakeListening)
        XCTAssertFalse(flags.pilotEnabled)
        XCTAssertFalse(flags.cloudFastLane)
    }

    func testIdleAndErrorDoNotAnimate() {
        XCTAssertFalse(PresenceState.idle.animatesWhenMotionEnabled)
        XCTAssertFalse(PresenceState.error.animatesWhenMotionEnabled)
        XCTAssertTrue(PresenceState.listening.animatesWhenMotionEnabled)
        XCTAssertTrue(PresenceState.thinking.animatesWhenMotionEnabled)
        XCTAssertTrue(PresenceState.speaking.animatesWhenMotionEnabled)
        XCTAssertTrue(PresenceState.toolRunning.animatesWhenMotionEnabled)
        XCTAssertTrue(PresenceState.approvalNeeded.animatesWhenMotionEnabled)
    }

    func testChannelURLAllowsOnlyLoopbackOrHttpsTailscale() {
        XCTAssertTrue(SafetyGuards.isAllowedChannelURL(URL(string: "http://127.0.0.1:8000")!))
        XCTAssertTrue(SafetyGuards.isAllowedChannelURL(URL(string: "https://yi-server.tail1234.ts.net")!))
        XCTAssertTrue(SafetyGuards.isAllowedChannelURL(URL(string: "https://100.100.10.20:8443")!))
        XCTAssertFalse(SafetyGuards.isAllowedChannelURL(URL(string: "http://yi-server.tail1234.ts.net")!))
        XCTAssertFalse(SafetyGuards.isAllowedChannelURL(URL(string: "https://example.com")!))
    }

    func testPilotRefusesSecureFieldsPasswordsAndCards() {
        XCTAssertTrue(
            SafetyGuards.inspectPilotInput(text: "hello", targetRole: "AXSecureTextField").refused
        )
        XCTAssertTrue(
            SafetyGuards.inspectPilotInput(text: "4111 1111 1111 1111", targetRole: "AXTextField").refused
        )
        XCTAssertTrue(
            SafetyGuards.inspectPilotInput(text: "my password is abc", targetRole: "AXTextField").refused
        )
        XCTAssertFalse(
            SafetyGuards.inspectPilotInput(text: "Tomorrow standup at 10am", targetRole: "AXTextArea").refused
        )
    }

    func testWakeEngineEnrollmentAndSpeakerRejection() throws {
        let tmp = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let engine = WakeVoiceEngine(storageDirectory: tmp)
        XCTAssertFalse(engine.wakeListeningEnabled)
        XCTAssertFalse(engine.setWakeListening(enabled: true))

        XCTAssertFalse(try engine.recordEnrollmentPhrase())
        XCTAssertFalse(try engine.recordEnrollmentPhrase())
        XCTAssertTrue(try engine.recordEnrollmentPhrase())
        XCTAssertTrue(engine.isOwnerEnrolled)

        let ownerCheck = engine.verifySpeaker(speakerType: "owner", similarityScore: 0.92)
        XCTAssertTrue(ownerCheck.accepted)
        XCTAssertFalse(ownerCheck.cloudAudioSent)

        let mediaCheck = engine.verifySpeaker(speakerType: "media", similarityScore: 0.25)
        XCTAssertFalse(mediaCheck.accepted)
        XCTAssertEqual(mediaCheck.reason, "media_playback_rejected")
    }

    func testPilotEmergencyStopAndDryRun() throws {
        let pilot = PilotAccessibilityEngine()
        XCTAssertFalse(pilot.pilotEnabled)
        XCTAssertTrue(pilot.dryRunMode)
        XCTAssertFalse(pilot.visionConsentEnabled)

        let plan = PilotActionPlan(
            id: "p1",
            previewId: "prev0001",
            payloadHash: "sha256:abc",
            title: "Write standup note",
            appName: "Notes",
            steps: [
                PilotActionStep(
                    id: 1,
                    action: "type_text",
                    targetRole: "AXTextArea",
                    targetLabel: "Note body",
                    detail: "Type summary",
                    mutating: true,
                    textPayload: "Summary ready"
                )
            ]
        )
        pilot.enqueuePlan(plan)
        let status = try pilot.approveAndExecute(planId: "p1", expectedPayloadHash: "sha256:abc")
        XCTAssertEqual(status, .completedDryRun)

        pilot.triggerEmergencyStop()
        XCTAssertTrue(pilot.emergencyStopActive)
        XCTAssertFalse(pilot.setPilotEnabled(true))
    }

    func testPrivacyRouterBlocksPrivateContextAndRespectsKillSwitch() {
        var cfg = CloudFastLaneConfig(
            enabled: true,
            killSwitch: false,
            selectedProviders: [.nvidiaNim],
            rateLimited: false
        )
        let casual = SafetyGuards.previewPrivacyRoute(
            prompt: "Why is the sky blue?",
            privateContextDomains: [],
            config: cfg
        )
        XCTAssertEqual(casual.route, "cloud_fast_lane")

        let privateTurn = SafetyGuards.previewPrivacyRoute(
            prompt: "Summarize my latest Gmail email",
            privateContextDomains: [],
            config: cfg
        )
        XCTAssertEqual(privateTurn.route, "local")

        cfg.killSwitch = true
        let killed = SafetyGuards.previewPrivacyRoute(
            prompt: "Why is the sky blue?",
            privateContextDomains: [],
            config: cfg
        )
        XCTAssertEqual(killed.route, "local")
    }
}
