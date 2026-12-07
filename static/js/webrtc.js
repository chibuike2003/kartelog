let localStream = null;
let peerConnection = null;
let activeCallOrderId = null;

const rtcConfig = {
    iceServers: [{ urls: 'stun:stun.l.google.com:19302' }]
};

if (typeof socket !== "undefined") {
    socket.on("connect_error", (err) => {
        console.error("Socket.IO connection error:", err.message || err);
    });
}

async function startKartelogCall(orderId, videoEnabled = true) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        alert("Camera/Microphone requires HTTPS or http://localhost / http://127.0.0.1.");
        return;
    }

    try {
        activeCallOrderId = orderId;
        socket.emit('join_order_room', { order_id: orderId });
        document.getElementById('callModal').classList.remove('hidden');
        document.getElementById('callStatusText').innerText = videoEnabled
            ? "Requesting Camera & Microphone..."
            : "Requesting Microphone...";

        localStream = await navigator.mediaDevices.getUserMedia({
            video: videoEnabled,
            audio: true
        });
        document.getElementById('localVideo').srcObject = localStream;

        createPeerConnection(orderId);
        const offer = await peerConnection.createOffer();
        await peerConnection.setLocalDescription(offer);

        socket.emit('webrtc_signal', {
            order_id: orderId,
            type: 'offer',
            sdp: offer,
            video: videoEnabled
        });
        document.getElementById('callStatusText').innerText = "Ringing... Waiting for other party";
    } catch (err) {
        console.error("Media/Call error:", err);
        alert("Could not start call: " + (err.message || "Permission or device error"));
        endKartelogCall();
    }
}

function createPeerConnection(orderId) {
    peerConnection = new RTCPeerConnection(rtcConfig);
    localStream.getTracks().forEach(track => peerConnection.addTrack(track, localStream));

    peerConnection.ontrack = (event) => {
        if (event.streams && event.streams[0]) {
            document.getElementById('remoteVideo').srcObject = event.streams[0];
            document.getElementById('callStatusText').innerText = "Connected - Live Call Active";
        }
    };

    peerConnection.onicecandidate = (event) => {
        if (event.candidate) {
            socket.emit('webrtc_signal', {
                order_id: orderId,
                type: 'candidate',
                candidate: event.candidate
            });
        }
    };
}

socket.on('webrtc_signal', async (data) => {
    try {
        if (data.type === 'offer') {
            activeCallOrderId = data.order_id;
            document.getElementById('callModal').classList.remove('hidden');
            document.getElementById('callStatusText').innerText = "Connecting Incoming Call...";

            localStream = await navigator.mediaDevices.getUserMedia({
                video: Boolean(data.video),
                audio: true
            });
            document.getElementById('localVideo').srcObject = localStream;

            createPeerConnection(data.order_id);
            await peerConnection.setRemoteDescription(new RTCSessionDescription(data.sdp));
            const answer = await peerConnection.createAnswer();
            await peerConnection.setLocalDescription(answer);

            socket.emit('webrtc_signal', {
                order_id: data.order_id,
                type: 'answer',
                sdp: answer
            });
            document.getElementById('callStatusText').innerText = "Connected - Live Call Active";
        } else if (data.type === 'answer' && peerConnection) {
            await peerConnection.setRemoteDescription(new RTCSessionDescription(data.sdp));
        } else if (data.type === 'candidate' && peerConnection && data.candidate) {
            await peerConnection.addIceCandidate(new RTCIceCandidate(data.candidate));
        }
    } catch (err) {
        console.error("Signal handling error:", err);
    }
});

function endKartelogCall() {
    if (localStream) {
        localStream.getTracks().forEach(t => t.stop());
        localStream = null;
    }
    if (peerConnection) {
        peerConnection.close();
        peerConnection = null;
    }
    const localVid = document.getElementById('localVideo');
    const remoteVid = document.getElementById('remoteVideo');
    if (localVid) localVid.srcObject = null;
    if (remoteVid) remoteVid.srcObject = null;
    document.getElementById('callModal').classList.add('hidden');
}
