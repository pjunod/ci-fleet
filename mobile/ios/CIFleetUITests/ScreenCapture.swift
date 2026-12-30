import XCTest

/// Captures the app's screens for the verification sheets (docs/mobile/PLAN.md D9): it launches the
/// app at each route against the fixture and writes what is on screen to a folder on the Mac.
///
///     TEST_RUNNER_CAPTURE_URL=http://127.0.0.1:8793 TEST_RUNNER_CAPTURE_DIR=/path/to/shots \
///     TEST_RUNNER_CAPTURE_ROUTES='ipad-fleet=fleet/host/host2;ipad-capacity=more/capacity' \
///     TEST_RUNNER_CAPTURE_LANDSCAPE=1 xcodebuild -scheme CIFleetCapture -destination ... test
///
/// `CAPTURE_TOKEN` signs in first with the fixture's token (tests/coordination_fixture.py: any token
/// is the login `sam`). It is not part of `make mobile-ios-test`; with no routes given it does nothing.
final class ScreenCapture: XCTestCase {
    @MainActor
    func testCaptureRoutes() throws {
        let environment = ProcessInfo.processInfo.environment
        guard let routes = environment["CAPTURE_ROUTES"], let folder = environment["CAPTURE_DIR"],
              let url = environment["CAPTURE_URL"] else {
            throw XCTSkip("no routes to capture")
        }
        XCUIDevice.shared.orientation = environment["CAPTURE_LANDSCAPE"] == "1" ? .landscapeLeft : .portrait
        let app = XCUIApplication()
        if let token = environment["CAPTURE_TOKEN"], !token.isEmpty {
            app.launchArguments = ["-collectorURL", url, "-route", "more"]
            app.launch()
            let field = app.secureTextFields["more.token"]
            if field.waitForExistence(timeout: 8) {
                field.tap()
                field.typeText(token + "\n")
                XCTAssertTrue(app.buttons["more.signout"].waitForExistence(timeout: 8), "the fixture's token signs in")
            }
        }
        for pair in routes.split(separator: ";") {
            let parts = pair.split(separator: "=", maxSplits: 1).map(String.init)
            guard parts.count == 2 else { continue }
            // "fleet/host/host2@place.capacity" opens the route, then taps what carries that identifier;
            // "@^" scrolls up instead, "@!Allow" answers a prompt of the system's with that button,
            // "@wait" lets four seconds pass, and "@lock" locks the device and leaves `locked.mark` in
            // the folder, so whoever runs the capture can deliver notifications to the lock screen.
            let steps = parts[1].split(separator: "@").map(String.init)
            app.launchArguments = ["-collectorURL", url, "-route", steps[0]]
            app.launch()
            for tap in steps.dropFirst() {
                if tap == "^" {  // "fleet/host/host2@^@^": scrolled twice
                    app.swipeUp(velocity: .fast)
                    continue
                }
                if tap == "wait" {
                    Thread.sleep(forTimeInterval: 4)
                    continue
                }
                if tap == "lock" {
                    // XCUIDevice has a Home button and no lock button of its own; the Simulator's is this.
                    XCUIDevice.shared.perform(NSSelectorFromString("pressLockButton"))
                    try Data().write(to: URL(fileURLWithPath: folder).appendingPathComponent("locked.mark"))
                    continue
                }
                if tap.hasPrefix("!") {
                    let button = XCUIApplication(bundleIdentifier: "com.apple.springboard").buttons[String(tap.dropFirst())].firstMatch
                    if button.waitForExistence(timeout: 8) { button.tap() }
                    continue
                }
                let element = app.descendants(matching: .any)[tap].firstMatch
                XCTAssertTrue(element.waitForExistence(timeout: 8), tap)
                element.tap()
            }
            // Two polls: every read the screen makes has answered.
            Thread.sleep(forTimeInterval: 7)
            // The screen's own pixels are the device's upright portrait; drawn again they are as held.
            let screen = XCUIScreen.main.screenshot().image
            let format = UIGraphicsImageRendererFormat()
            format.scale = screen.scale
            let shot = UIGraphicsImageRenderer(size: screen.size, format: format).pngData { _ in screen.draw(at: .zero) }
            try shot.write(to: URL(fileURLWithPath: folder).appendingPathComponent(parts[0] + ".png"))
        }
    }
}
