import XCTest

/// Files a person puts in the Import folder aren't encrypted by Catchlight. The folder chooser
/// says so, and the Start over wording speaks only of the Takes' and Scripts' cloud copies.
/// The tests read the sources and the catalogs, so they hold the wording the app draws.
final class ImportFolderWordingTests: XCTestCase {
    private let chooser = "Choose a folder in iCloud Drive, Dropbox or any cloud you use. Your Takes and Scripts are encrypted there. Anything you put in its Import folder isn't encrypted by Catchlight."
    private let note = "Erases every Take and Script here and creates a new Privacy phrase. Cloud copies of your Takes and Scripts become unreadable too. Export first, it's the only way back."
    private let exportOffer = "Export them now. It's the only way to keep them. Erasing makes cloud copies of your Takes and Scripts unreadable."
    private let confirmation = "This deletes every Take and Script on this device and the Privacy phrase that unlocks them. Takes and Scripts in your cloud folder will be unreadable. Files in the Import folder stay readable. This can't be undone."

    private var repo: URL { WebViewHarness.repoUI.deletingLastPathComponent() }

    private func source(_ path: String) throws -> String {
        try String(contentsOf: repo.appendingPathComponent(path), encoding: .utf8)
    }

    private func translations(of key: String, in path: String) throws -> [String: String] {
        let data = try Data(contentsOf: repo.appendingPathComponent(path))
        let root = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        let entry = try XCTUnwrap((root["strings"] as? [String: Any])?[key] as? [String: Any], "no key: \(key)")
        let localizations = try XCTUnwrap(entry["localizations"] as? [String: Any])
        return localizations.compactMapValues {
            (($0 as? [String: Any])?["stringUnit"] as? [String: Any])?["value"] as? String
        }
    }

    func testTheFolderChooserAndStartOverDrawTheNewWording() throws {
        XCTAssertTrue(try source("App/Sources/Sync/SyncFolder.swift").contains("\"\(chooser)\""), chooser)
        let settings = try source("ui/settings.js")
        for sentence in [note, exportOffer, confirmation] {
            XCTAssertTrue(settings.contains("\"\(sentence)\""), "Settings does not draw: \(sentence)")
        }
    }

    func testTheNewWordingIsTranslatedIntoEveryLanguage() throws {
        let keys = [(chooser, "App/Resources/Localizable.xcstrings")]
            + [note, exportOffer, confirmation].map { ($0, "ui/l10n/Localizable.xcstrings") }
        for (key, path) in keys {
            let translated = try translations(of: key, in: path).filter { $0.key != "en" }
            XCTAssertEqual(translated.count, 18, key)
            XCTAssertFalse(translated.values.contains(""), key)
        }
    }

    func testEveryTranslationThatShouldNameTheImportFolderDoes() throws {
        for (key, path) in [(chooser, "App/Resources/Localizable.xcstrings"), (confirmation, "ui/l10n/Localizable.xcstrings")] {
            for (language, value) in try translations(of: key, in: path) {
                XCTAssertTrue(value.contains("Import"), "\(language) does not name the Import folder")
            }
        }
    }
}
