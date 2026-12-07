// Google Meet Voice & Video Call Launcher + PWA Mobile App Install Trigger
let deferredInstallPrompt = null;

window.addEventListener('beforeinstallprompt', (e) => {
    e.preventDefault();
    deferredInstallPrompt = e;
});

async function downloadKartelogMobileApp() {
    if (deferredInstallPrompt) {
        deferredInstallPrompt.prompt();
        const choice = await deferredInstallPrompt.userChoice;
        deferredInstallPrompt = null;
        if (choice.outcome === 'accepted') {
            alert("Kartelog mobile app is installing on your phone!");
            return;
        }
    }
    alert(
        "To install Kartelog on your phone as a mobile app:\n" +
        "• Android (Chrome): Tap the menu (⋮) -> 'Install app' or 'Add to Home screen'.\n" +
        "• iPhone (Safari): Tap Share (↑) -> 'Add to Home Screen'."
    );
}

function launchGoogleMeetCall(orderId, meetUrl, modeLabel = "Video & Voice Call") {
    if (typeof socket !== "undefined") {
        socket.emit('join_order_room', { order_id: orderId });
    }
    const targetLink = meetUrl && meetUrl.startsWith("https://") ? meetUrl : "https://meet.google.com/new";
    window.open(targetLink, "_blank", "noopener,noreferrer");
}

if ('serviceWorker' in navigator) {
    window.addEventListener('load', () => {
        navigator.serviceWorker.register('/sw.js').catch(() => {});
    });
}
