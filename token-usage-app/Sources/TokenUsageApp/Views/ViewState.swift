import SwiftUI

// Select the property wrapper because the macOS 27 SDK also exposes a State macro
// whose plug-in is unavailable with the standalone Command Line Tools.
typealias ViewState = SwiftUI.State
