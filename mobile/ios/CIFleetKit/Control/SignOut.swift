import Foundation

/// What signing out left at the collector. On the device nothing is left either way.
public struct SignedOut: Equatable, Sendable {
    /// The collector was told to forget the token: the person passed the prompt and it answered.
    public var tokenForgotten: Bool
    /// This device's push registration is gone from the collector, or it had none.
    public var deviceRemoved: Bool

    public init(tokenForgotten: Bool, deviceRemoved: Bool) {
        self.tokenForgotten = tokenForgotten
        self.deviceRemoved = deviceRemoved
    }

    public static let forgotten = "Signed out. The collector has forgotten the token."
    public static let notTold = "Signed out on this device. The collector was not told; what it remembers of the token lapses within 5 minutes."
    public static let stillListed = "It still lists this device for notifications: revoke it under More, Devices, from a signed-in device."

    /// As sentences for the screen; the Android type says the same.
    public var words: String {
        (tokenForgotten ? Self.forgotten : Self.notTold) + (deviceRemoved ? "" : " " + Self.stillListed)
    }
}

extension ControlClient {
    /// Signs out of this collector, in the order that leaves nothing of this device behind there.
    ///
    /// First the device removes its own push registration, with its device token. That needs no
    /// prompt, so it is done whether or not the person then passes one; done later, the registration
    /// would outlive the sign-out with nothing on this device left to remove it. Then the collector is
    /// told to forget the operator's token, which does need the prompt. Last, both tokens are dropped
    /// from this device, whatever the collector said.
    public func signOut(vault: TokenVault, registrar: DeviceRegistrar) async -> SignedOut {
        var deviceRemoved = true
        do {
            try await registrar.unregister()
        } catch .notRegistered {
        } catch {
            deviceRemoved = false
        }
        var tokenForgotten = false
        if let token = try? await vault.read(reason: "Sign out of the collector") {
            tokenForgotten = (try? await signOut(token: token)) != nil
        }
        try? vault.remove()
        return SignedOut(tokenForgotten: tokenForgotten, deviceRemoved: deviceRemoved)
    }
}
