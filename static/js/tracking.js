const socket = io({ transports: ['websocket', 'polling'] });
let gmapInstance = null;
let gmapRiderMarker = null;
let gmapRouteLine = null;
let fallbackMap = null;
let fallbackRiderMarker = null;
let fallbackRouteLine = null;

function computeHaversineKm(lat1, lon1, lat2, lon2) {
    const R = 6371;
    const dLat = (lat2 - lat1) * Math.PI / 180;
    const dLon = (lon2 - lon1) * Math.PI / 180;
    const a = Math.sin(dLat / 2) * Math.sin(dLat / 2) +
              Math.cos(lat1 * Math.PI / 180) * Math.cos(lat2 * Math.PI / 180) *
              Math.sin(dLon / 2) * Math.sin(dLon / 2);
    return R * (2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a)));
}

function updateLiveEtaBadge(orderId, rLat, rLng, dLat, dLng) {
    const badge = document.getElementById(`eta-badge-${orderId}`);
    if (!badge) return;
    const distKm = computeHaversineKm(rLat, rLng, dLat, dLng);
    const etaMins = Math.max(2, Math.round((distKm / 28) * 60));
    badge.innerText = `Google Maps Live Distance: ${distKm.toFixed(2)} km • Est. Arrival: ~${etaMins} mins`;
}

function initOrderLiveMap(orderId, bizLat, bizLng, riderLat, riderLng, isRider, destLat = 6.4750, destLng = 3.5920) {
    socket.emit('join_order_room', { order_id: orderId });
    const mapContainer = document.getElementById(`map-${orderId}`);
    if (!mapContainer) return;

    updateLiveEtaBadge(orderId, riderLat, riderLng, destLat, destLng);

    if (window.google && window.google.maps) {
        const centerPt = { lat: riderLat || bizLat, lng: riderLng || bizLng };
        gmapInstance = new google.maps.Map(mapContainer, {
            center: centerPt,
            zoom: 14,
            mapTypeControl: true
        });

        new google.maps.Marker({
            position: { lat: bizLat, lng: bizLng },
            map: gmapInstance,
            title: "Verified Vendor / Pickup"
        });

        new google.maps.Marker({
            position: { lat: destLat, lng: destLng },
            map: gmapInstance,
            title: "Customer Delivery Destination"
        });

        gmapRiderMarker = new google.maps.Marker({
            position: { lat: riderLat, lng: riderLng },
            map: gmapInstance,
            title: "Live Dispatch Rider"
        });

        gmapRouteLine = new google.maps.Polyline({
            path: [
                { lat: bizLat, lng: bizLng },
                { lat: riderLat, lng: riderLng },
                { lat: destLat, lng: destLng }
            ],
            geodesic: true,
            strokeColor: "#059669",
            strokeOpacity: 0.9,
            strokeWeight: 4,
            map: gmapInstance
        });

        socket.on('live_rider_location', (data) => {
            if (data.order_id === orderId && gmapRiderMarker) {
                const nextPos = { lat: data.lat, lng: data.lng };
                gmapRiderMarker.setPosition(nextPos);
                gmapRouteLine.setPath([
                    { lat: bizLat, lng: bizLng },
                    nextPos,
                    { lat: destLat, lng: destLng }
                ]);
                gmapInstance.panTo(nextPos);
                updateLiveEtaBadge(orderId, data.lat, data.lng, destLat, destLng);
            }
        });
    } else if (window.L) {
        fallbackMap = L.map(`map-${orderId}`).setView([riderLat || bizLat, riderLng || bizLng], 14);
        L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
            attribution: '&copy; Kartelog Map'
        }).addTo(fallbackMap);

        L.marker([bizLat, bizLng]).addTo(fallbackMap).bindPopup("<b>Vendor / Pickup</b>");
        L.marker([destLat, destLng]).addTo(fallbackMap).bindPopup("<b>Delivery Destination</b>");
        fallbackRiderMarker = L.marker([riderLat, riderLng]).addTo(fallbackMap).bindPopup("<b>Live Dispatch Rider</b>").openPopup();
        fallbackRouteLine = L.polyline([[bizLat, bizLng], [riderLat, riderLng], [destLat, destLng]], {
            color: '#059669', weight: 4, dashArray: '8, 6'
        }).addTo(fallbackMap);

        socket.on('live_rider_location', (data) => {
            if (data.order_id === orderId && fallbackRiderMarker) {
                fallbackRiderMarker.setLatLng([data.lat, data.lng]);
                fallbackRouteLine.setLatLngs([[bizLat, bizLng], [data.lat, data.lng], [destLat, destLng]]);
                fallbackMap.panTo([data.lat, data.lng]);
                updateLiveEtaBadge(orderId, data.lat, data.lng, destLat, destLng);
            }
        });
    }

    if (isRider && navigator.geolocation) {
        navigator.geolocation.watchPosition((pos) => {
            socket.emit('rider_gps_update', {
                order_id: orderId,
                lat: pos.coords.latitude,
                lng: pos.coords.longitude
            });
        }, (err) => console.warn("GPS Watch:", err), { enableHighAccuracy: true });
    }
}
