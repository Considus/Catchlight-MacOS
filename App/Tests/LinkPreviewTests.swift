import AppKit
import WebKit
import XCTest

/// A force-click (or three-finger tap) preview would fetch a link's page inside the app, so no
/// web view the window makes may allow one.
final class LinkPreviewTests: XCTestCase {
    private var defaults: UserDefaults!
    private var suite: String!
    private var controllers: [MainWindowController] = []

    override func setUp() {
        suite = "catchlight-link-preview-\(UUID())"
        defaults = UserDefaults(suiteName: suite)
    }

    override func tearDown() {
        controllers.forEach { $0.window?.close() }
        controllers = []
        defaults.removePersistentDomain(forName: suite)
    }

    private func controller() -> MainWindowController {
        let mirror = LibraryMirror(reminders: MacReminders(centre: FakeCentre()), spotlight: RecordingSpotlightIndexer(), defaults: defaults)
        let made = MainWindowController(vault: nil, notifications: FakeCentre(), mirror: mirror, defaults: defaults, uiRoot: WebViewHarness.repoUI)
        controllers.append(made)
        return made
    }

    /// Spins the run loop until `done` is true, for at most 30 seconds.
    private func waitUntil(_ what: String, _ done: () -> Bool) {
        let deadline = Date().addingTimeInterval(30)
        while !done() && Date() < deadline { RunLoop.current.run(until: Date().addingTimeInterval(0.02)) }
        XCTAssertTrue(done(), what)
    }

    func testTheFirstWebViewAllowsNoLinkPreview() {
        XCTAssertFalse(controller().webView.allowsLinkPreview)
    }

    func testARemadeWebViewAllowsNoLinkPreview() {
        let live = controller()
        let before = live.webView
        waitUntil("the page did not load") { !before.isLoading && before.url == MainWindowController.startURL }

        live.bridge.writingToolsChanged()   // what makes the window remake its web view
        waitUntil("the web view was not remade") { live.webView !== before }

        XCTAssertFalse(live.webView.allowsLinkPreview)
    }
}
