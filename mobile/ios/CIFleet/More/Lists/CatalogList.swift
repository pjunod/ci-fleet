import CIFleetKit
import SwiftUI

struct CatalogList: View {
    var body: some View {
        FleetScreen(needs: { fleet in [fleet.catalog] }) { fleet, _ in
            if let catalog = fleet.catalog.value {
                ReadLine(text: "The job catalog, revision \(count(catalog.revision)).")
                SectionHeading(title: "Source")
                Fact(name: "Repository", value: catalog.repo ?? "–")
                Fact(name: "Branch", value: catalog.branch ?? "–")
                Fact(name: "Editable here", value: catalog.editable.map { $0 ? "yes" : "no" } ?? "–", mono: false)
                names("Jobs", catalog.jobs, empty: "The catalog holds no job.")
                names("Images", catalog.images, empty: "The catalog holds no image.")
                if let removed = catalog.removed, !removed.isEmpty { names("Removed", removed, empty: "") }
                SectionHeading(title: "Repositories", trailing: "\(catalog.repos?.count ?? 0)")
                ForEach(catalog.repos ?? [], id: \.self) { repo in
                    ItemRow(glyph: repo == catalog.repo ? .check : .ring, tone: repo == catalog.repo ? .blue : .neutral,
                            title: repo, mono: true, details: repo == catalog.repo ? ["The catalog's repository."] : [])
                }
            }
        }
    }

    @ViewBuilder
    private func names(_ title: String, _ entries: [String: JSONValue]?, empty: String) -> some View {
        let keys = (entries ?? [:]).keys.sorted()
        SectionHeading(title: title, trailing: "\(keys.count)")
        if keys.isEmpty { EmptyRow(text: empty, glyph: .ring, tone: .neutral) }
        ForEach(keys, id: \.self) { key in
            ItemRow(glyph: .ring, tone: .neutral, title: key, mono: true)
        }
    }
}
