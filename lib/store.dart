// ============================================================
// store.dart — State, Offline Storage, Auth, GPS & Dwell Detection
// ============================================================

import 'dart:async';
import 'dart:convert';
import 'dart:math';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart' show Brightness, ThemeMode;
import 'package:geolocator/geolocator.dart';
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';
import 'models.dart';
import 'data.dart';
import 'services/firebase_service.dart';

const bool _isFlutterTest = bool.fromEnvironment('FLUTTER_TEST');
// WARNING: --dart-define values are compiled into client artifacts and are NOT secrets.
// Shared admin tokens/PINs are ignored in release builds (!kDebugMode).
const String _envApiToken = String.fromEnvironment('ACCESSPATH_API_TOKEN');
const String _envAdminToken = String.fromEnvironment('ACCESSPATH_ADMIN_TOKEN');
const String _envAdminPin = String.fromEnvironment('ACCESSPATH_ADMIN_PIN');

class AppStore extends ChangeNotifier {
  List<Place> places = [];
  AppUser? currentUser; // Logged-in user (Student or Admin)
  Position? myPos;

  // In-app targeted notifications
  List<AppNotification> notifications = [];
  int get unreadNotificationsCount => notifications.where((n) => !n.isRead).length;

  // IDs of custom places created by the signed-in user on this device
  Set<String> myCustomPlaceIds = {};

  // Active Safety & Animal Hazard Beacons (Real-time Vision Detection)
  List<SafetyHazardBeacon> activeHazards = [];

  // Dynamic Theme mode (persisted; defaults to system)
  ThemeMode themeMode = ThemeMode.system;
  bool get isDarkMode {
    if (themeMode == ThemeMode.system) {
      return PlatformDispatcher.instance.platformBrightness == Brightness.dark;
    }
    return themeMode == ThemeMode.dark;
  }

  String _runtimeAdminToken = '';

  void setRuntimeAdminToken(String token) {
    _runtimeAdminToken = token.trim();
  }

  Map<String, String> _authHeaders({bool requireAdmin = false}) {
    final debugAdminToken = kDebugMode ? _envAdminToken : '';
    final adminToken = _runtimeAdminToken.isNotEmpty ? _runtimeAdminToken : debugAdminToken;
    final token = requireAdmin ? adminToken : (adminToken.isNotEmpty ? adminToken : _envApiToken);
    return {
      'Content-Type': 'application/json; charset=utf-8',
      if (token.isNotEmpty) 'Authorization': 'Bearer $token',
    };
  }

  String _hashPassword(String password, String salt) {
    // Iterative FNV-1a/mixing digest in pure Dart so passwords are never stored in plaintext
    var bytes = utf8.encode('$salt:$password');
    var h1 = 0x811c9dc5;
    var h2 = 0x9e3779b9;
    for (var round = 0; round < 1000; round++) {
      for (final b in bytes) {
        h1 ^= b;
        h1 = (h1 * 0x01000193) & 0xffffffff;
        h2 ^= (b + round) & 0xff;
        h2 = (h2 * 0x85ebca6b) & 0xffffffff;
      }
      bytes = utf8.encode('$h1:$h2:$salt');
    }
    return '${h1.toRadixString(16).padLeft(8, '0')}${h2.toRadixString(16).padLeft(8, '0')}';
  }

  // Backend sync config (Local Server, Vercel Serverless & Firebase Cloud)
  bool isSyncing = false;
  bool isOnline = true;
  Timer? _syncTimer;
  bool isFirstTimeUser = false;
  String? customBackendUrl;

  // Auto-detect server URL: defaults to production Vercel cloud server
  String get serverBaseUrl {
    if (customBackendUrl != null && customBackendUrl!.trim().isNotEmpty) {
      return customBackendUrl!.trim();
    }
    // Production Cloud Server deployed on Vercel
    return 'https://ism-access-path.vercel.app';
  }

  // Dwell detection internals
  String? _dwellId;
  DateTime? _dwellStart;
  final _prompted = <String>{};
  Timer? _timer;

  void Function(Place)? onDwell;

  bool get isLoggedIn => currentUser != null;
  bool get isAdmin => currentUser?.role == UserRole.admin;

  // Backward compatibility alias
  AppUser? get profile => currentUser;

  // ---------------- SAVE / LOAD & SYNC ----------------

  Future<void> load() async {
    final sp = await SharedPreferences.getInstance();
    final hasOpenedBefore = sp.getBool('hasOpenedBefore') ?? false;
    isFirstTimeUser = !hasOpenedBefore;

    // Restore persisted theme mode (defaults to system)
    final savedTheme = sp.getString('themeMode');
    themeMode = switch (savedTheme) {
      'dark' => ThemeMode.dark,
      'light' => ThemeMode.light,
      _ => ThemeMode.system,
    };
    myCustomPlaceIds = (sp.getStringList('myCustomPlaceIds') ?? []).toSet();
    customBackendUrl = sp.getString('customBackendUrl');

    final userJson = sp.getString('currentUser');
    if (userJson != null) {
      currentUser = AppUser.fromJson(jsonDecode(userJson));
      await fetchNotifications();
    } else {
      currentUser = null;
    }

    final dj = sp.getString('places');
    places = dj != null
        ? (jsonDecode(dj) as List).map((e) => Place.fromJson(e)).toList()
        : seedPlaces();

    final hzJson = sp.getString('active_campus_hazards');
    activeHazards = hzJson != null
        ? (jsonDecode(hzJson) as List).map((e) => SafetyHazardBeacon.fromJson(e)).toList()
        : _seedHazards();
    fetchHazards();

    // Start background sync with backend server & Firebase Cloud
    syncWithBackend();
    _startSyncTimer();
  }

  List<SafetyHazardBeacon> _seedHazards() => [
        SafetyHazardBeacon(
          id: 'hz_seed_1',
          type: 'animal_dog',
          title: 'Stray Dog Pack spotted',
          description: '3-4 aggressive dogs resting near Amber Hostel ramp walkway. Acoustic repeller active.',
          lat: 23.8129,
          lng: 86.4402,
          severity: 'high',
          threatClass: 'dog',
          reportedBy: 'Amber Hall Warden',
          timestamp: DateTime.now().subtract(const Duration(minutes: 8)),
        ),
        SafetyHazardBeacon(
          id: 'hz_seed_2',
          type: 'animal_monkey',
          title: 'Simian / Monkey troop near tree line',
          description: 'Monkeys reported grabbing snack packets along Student Activity Centre (SAC) pathway.',
          lat: 23.8160,
          lng: 86.4428,
          severity: 'medium',
          threatClass: 'monkey',
          reportedBy: 'SAC Security Post',
          timestamp: DateTime.now().subtract(const Duration(minutes: 25)),
        ),
      ];

  Future<void> setCustomBackendUrl(String? url) async {
    customBackendUrl = url?.trim();
    final sp = await SharedPreferences.getInstance();
    if (customBackendUrl != null && customBackendUrl!.isNotEmpty) {
      await sp.setString('customBackendUrl', customBackendUrl!);
    } else {
      await sp.remove('customBackendUrl');
    }
    notifyListeners();
    syncWithBackend();
  }

  Future<void> toggleTheme() async {
    final currentlyDark = isDarkMode;
    themeMode = currentlyDark ? ThemeMode.light : ThemeMode.dark;
    final sp = await SharedPreferences.getInstance();
    await sp.setString('themeMode', themeMode == ThemeMode.dark ? 'dark' : 'light');
    notifyListeners();
  }

  Future<void> setThemeMode(ThemeMode mode) async {
    themeMode = mode;
    final sp = await SharedPreferences.getInstance();
    await sp.setString(
      'themeMode',
      switch (mode) {
        ThemeMode.dark => 'dark',
        ThemeMode.light => 'light',
        ThemeMode.system => 'system',
      },
    );
    notifyListeners();
  }

  void _startSyncTimer() {
    _syncTimer?.cancel();
    // Poll backend every 6 seconds so updates on device A reflect on device B in real-time
    _syncTimer = Timer.periodic(const Duration(seconds: 6), (_) {
      pullUpdatesFromBackend();
      fetchHazards();
      if (currentUser != null) {
        fetchNotifications();
      }
    });
  }

  // Fetch active safety hazards from backend
  Future<void> fetchHazards() async {
    if (_isFlutterTest) return;
    try {
      final uri = Uri.parse('$serverBaseUrl/api/hazards');
      final res = await http.get(uri).timeout(const Duration(seconds: 4));
      if (res.statusCode == 200) {
        final data = jsonDecode(res.body);
        if (data['hazards'] is List) {
          final serverHazards = (data['hazards'] as List)
              .map((e) => SafetyHazardBeacon.fromJson(e))
              .toList();
          if (serverHazards.isNotEmpty) {
            activeHazards = serverHazards;
            final sp = await SharedPreferences.getInstance();
            sp.setString('active_campus_hazards', jsonEncode(activeHazards.map((h) => h.toJson()).toList()));
            notifyListeners();
          }
        }
      }
    } catch (_) {}
  }

  // Broadcast safety hazard beacon (pins to map, triggers sound/light alert, and syncs to community)
  Future<void> broadcastHazard(SafetyHazardBeacon beacon) async {
    activeHazards.removeWhere((h) => h.id == beacon.id);
    activeHazards.insert(0, beacon);
    save();
    notifyListeners();

    // Add local notification
    notifications.insert(0, AppNotification(
      id: 'local_hazard_${DateTime.now().millisecondsSinceEpoch}',
      targetUser: currentUser?.name ?? 'all',
      fromUser: beacon.reportedBy,
      title: '${beacon.icon} Campus Hazard Alert: ${beacon.title}',
      message: '${beacon.description} Location pinned on campus map.',
      placeId: beacon.id,
      time: DateTime.now(),
    ));
    notifyListeners();

    // Instant multi-device push to backend server
    if (!_isFlutterTest && _envApiToken.isNotEmpty) {
      http.post(
        Uri.parse('$serverBaseUrl/api/hazards'),
        headers: _authHeaders(),
        body: jsonEncode(beacon.toJson()),
      ).timeout(const Duration(seconds: 4)).catchError((_) => http.Response('', 500));
    }
  }

  // Fetch targeted notifications for this logged-in user
  Future<void> fetchNotifications() async {
    if (currentUser == null) return;
    if (_isFlutterTest || (_envApiToken.isEmpty && _envAdminToken.isEmpty)) return;
    try {
      final userQuery = Uri.encodeComponent(currentUser!.name);
      final uri = Uri.parse('$serverBaseUrl/api/notifications?user=$userQuery');
      final res = await http.get(uri, headers: _authHeaders()).timeout(const Duration(seconds: 4));
      if (res.statusCode == 200) {
        final data = jsonDecode(res.body);
        if (data['notifications'] is List) {
          notifications = (data['notifications'] as List)
              .map((e) => AppNotification.fromJson(e))
              .toList();
          notifyListeners();
        }
      }
    } catch (_) {}
  }

  // Mark in-app notifications as read
  Future<void> markNotificationsRead() async {
    for (final n in notifications) {
      n.isRead = true;
    }
    notifyListeners();
    if (currentUser == null || _envApiToken.isEmpty) return;
    try {
      final uri = Uri.parse('$serverBaseUrl/api/notifications/read');
      await http.post(
        uri,
        headers: _authHeaders(),
        body: jsonEncode({
          'user': currentUser!.name,
          'id': 'all',
        }),
      ).timeout(const Duration(seconds: 4));
    } catch (_) {}
  }

  Future<void> completeOnboarding() async {
    isFirstTimeUser = false;
    final sp = await SharedPreferences.getInstance();
    await sp.setBool('hasOpenedBefore', true);
    notifyListeners();
  }

  Future<void> save() async {
    final sp = await SharedPreferences.getInstance();
    if (currentUser != null) {
      final uJson = jsonEncode(currentUser!.toJson());
      sp.setString('currentUser', uJson);
      sp.setString('user_profile_${currentUser!.id}', uJson);
      sp.setString('user_profile_${currentUser!.rollNo.toLowerCase()}', uJson);
      sp.setString('user_profile_${currentUser!.email.toLowerCase()}', uJson);
    } else {
      sp.remove('currentUser');
    }
    sp.setString('places', jsonEncode(places.map((p) => p.toJson()).toList()));
    sp.setString('active_campus_hazards', jsonEncode(activeHazards.map((h) => h.toJson()).toList()));
    sp.setStringList('myCustomPlaceIds', myCustomPlaceIds.toList());

    // Also push to backend server and Firebase Cloud asynchronously
    syncWithBackend();
  }

  // Two-way synchronization with backend server & Firebase
  Future<void> syncWithBackend() async {
    // In automated widget testing, avoid outgoing HTTP calls
    if (_isFlutterTest) return;
    if (isSyncing) return;
    isSyncing = true;
    try {
      // 1. Sync with Local/Cloud Server when client auth token is configured
      if (_envApiToken.isNotEmpty || _envAdminToken.isNotEmpty) {
        final uri = Uri.parse('$serverBaseUrl/api/places/sync');
        final res = await http
            .post(
              uri,
              headers: _authHeaders(),
              body: jsonEncode({
                'places': places.map((p) => p.toJson()).toList(),
              }),
            )
            .timeout(const Duration(seconds: 4));

        if (res.statusCode == 200) {
          final data = jsonDecode(res.body);
          if (data['places'] is List) {
            final serverPlaces = (data['places'] as List)
                .map((e) => Place.fromJson(e))
                .toList();
            if (serverPlaces.isNotEmpty) {
              places = serverPlaces;
              isOnline = true;
              notifyListeners();
            }
          }
        }
      }

      // 2. Sync to Firebase Cloud
      await FirebaseService.instance.syncPlacesToFirebase(places);
    } catch (e) {
      // Try Firebase if local server unreachable
      try {
        await FirebaseService.instance.syncPlacesToFirebase(places);
      } catch (_) {}
      isOnline = false;
    } finally {
      isSyncing = false;
    }
  }

  // Poll updates from backend & Firebase
  Future<void> pullUpdatesFromBackend() async {
    if (_isFlutterTest) return;
    try {
      final uri = Uri.parse('$serverBaseUrl/api/places');
      final res = await http.get(uri).timeout(const Duration(seconds: 3));
      if (res.statusCode == 200) {
        final data = jsonDecode(res.body);
        if (data['places'] is List) {
          final serverList = (data['places'] as List)
              .map((e) => Place.fromJson(e))
              .toList();
          if (serverList.isNotEmpty) {
            places = serverList;
            isOnline = true;
            final sp = await SharedPreferences.getInstance();
            sp.setString('places', jsonEncode(places.map((p) => p.toJson()).toList()));
            notifyListeners();
            return;
          }
        }
      }
    } catch (_) {
      isOnline = false;
      // Fallback: poll from Firebase Cloud
      try {
        final fbPlaces = await FirebaseService.instance.fetchPlacesFromFirebase();
        if (fbPlaces != null && fbPlaces.isNotEmpty) {
          places = fbPlaces;
          notifyListeners();
        }
      } catch (_) {}
    }
  }

  // ---------------- AUTHENTICATION (3-TIER) ----------------

  // 1. Sign Up (New User)
  Future<void> signup({
    required String name,
    required String rollNo,
    required String email,
    required String password,
    String persona = 'General',
    String emoji = '🧑‍🎓',
  }) async {
    if (password.trim().length < 6) {
      throw ArgumentError('Password must be at least 6 characters.');
    }
    final user = AppUser(
      id: 'u_${DateTime.now().millisecondsSinceEpoch}',
      name: name,
      rollNo: rollNo,
      email: email,
      role: UserRole.student,
      avatarEmoji: emoji,
      needsPreference: persona,
    );
    final sp = await SharedPreferences.getInstance();
    final salt = Random.secure().nextInt(1 << 30).toRadixString(16);
    final credJson = jsonEncode({
      'salt': salt,
      'hash': _hashPassword(password, salt),
    });
    await sp.setString('user_cred_${rollNo.trim().toLowerCase()}', credJson);
    await sp.setString('user_cred_${email.trim().toLowerCase()}', credJson);

    currentUser = user;
    await save();
    if (!_isFlutterTest && _envApiToken.isNotEmpty) {
      http.post(
        Uri.parse('$serverBaseUrl/api/users'),
        headers: _authHeaders(),
        body: jsonEncode(user.toJson()),
      ).timeout(const Duration(seconds: 4)).catchError((_) => http.Response('', 500));
    }
    fetchNotifications();
    notifyListeners();
  }

  // 2. Already User Login (verifies password against stored credential hash)
  Future<bool> login({required String identifier, required String password}) async {
    if (password.isEmpty) return false;
    if (identifier.toLowerCase().contains('admin')) {
      return adminLogin(email: identifier, pin: password);
    }

    final sp = await SharedPreferences.getInstance();
    final cleanId = identifier.trim().toLowerCase();
    final savedProfile = sp.getString('user_profile_$cleanId');
    final savedCred = sp.getString('user_cred_$cleanId');
    if (savedProfile == null || savedCred == null) {
      return false;
    }

    try {
      final cred = jsonDecode(savedCred) as Map<String, dynamic>;
      final salt = cred['salt'] as String?;
      final expectedHash = cred['hash'] as String?;
      if (salt == null || expectedHash == null) return false;
      if (_hashPassword(password, salt) != expectedHash) {
        return false;
      }

      currentUser = AppUser.fromJson(jsonDecode(savedProfile));
      await save();
      fetchNotifications();
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  // 3. Admin Login (debug-only local PIN fallback; release builds require server-side auth)
  Future<bool> adminLogin({required String email, required String pin}) async {
    if (!kDebugMode || _envAdminPin.isEmpty || pin.isEmpty) {
      return false;
    }
    if (pin == _envAdminPin) {
      currentUser = AppUser(
        id: 'admin_1',
        name: 'IIT (ISM) Campus Admin',
        rollNo: 'FACULTY-ADMIN',
        email: email.isNotEmpty ? email : 'admin@iitism.ac.in',
        role: UserRole.admin,
        avatarEmoji: '🛡️',
        needsPreference: 'Campus Administration',
      );
      await save();
      fetchNotifications();
      notifyListeners();
      return true;
    }
    return false;
  }

  void logout() {
    currentUser = null;
    save();
    notifyListeners();
  }

  void setProfile(AppUser p) {
    currentUser = p;
    save();
    notifyListeners();
  }

  // ---------------- ADMIN ACTIONS ----------------

  void toggleLiftStatus(String placeId, bool isOperational) {
    if (!isAdmin) return;
    final idx = places.indexWhere((p) => p.id == placeId);
    if (idx != -1) {
      places[idx].isLiftOperational = isOperational;
      save();
      notifyListeners();
      if (!_isFlutterTest && _envAdminToken.isNotEmpty) {
        http.post(
          Uri.parse('$serverBaseUrl/api/admin/lift'),
          headers: _authHeaders(requireAdmin: true),
          body: jsonEncode({
            'placeId': placeId,
            'isLiftOperational': isOperational,
          }),
        ).timeout(const Duration(seconds: 4)).catchError((_) => http.Response('', 500));
      }
    }
  }

  void setAdminNotice(String placeId, String? notice) {
    if (!isAdmin) return;
    final idx = places.indexWhere((p) => p.id == placeId);
    if (idx != -1) {
      places[idx].adminNotice = notice;
      save();
      notifyListeners();
      if (!_isFlutterTest && _envAdminToken.isNotEmpty) {
        http.post(
          Uri.parse('$serverBaseUrl/api/admin/notice'),
          headers: _authHeaders(requireAdmin: true),
          body: jsonEncode({
            'placeId': placeId,
            'adminNotice': notice,
          }),
        ).timeout(const Duration(seconds: 4)).catchError((_) => http.Response('', 500));
      }
    }
  }

  // ---------------- DATA ACTIONS (CROSS-DEVICE SYNC) ----------------

  void addReview(Place p, Review r) {
    p.reviews.add(r);
    save();
    notifyListeners();

    // Instant push to backend for real-time reflection across devices
    if (!_isFlutterTest && _envApiToken.isNotEmpty) {
      http.post(
        Uri.parse('$serverBaseUrl/api/reviews'),
        headers: _authHeaders(),
        body: jsonEncode({
          'placeId': p.id,
          'review': r.toJson(),
        }),
      ).timeout(const Duration(seconds: 4)).catchError((_) => http.Response('', 500));
    }
  }

  void upvoteReview(Place p, Review r) {
    r.upvotes += 1;
    save();
    notifyListeners();

    // Send targeted like notification specifically to review author
    if (!_isFlutterTest && _envApiToken.isNotEmpty) {
      http.post(
        Uri.parse('$serverBaseUrl/api/reviews/like'),
        headers: _authHeaders(),
        body: jsonEncode({
          'placeId': p.id,
          'reviewUser': r.user,
          'likedBy': currentUser?.name ?? 'A fellow student',
          'placeName': p.name,
        }),
      ).timeout(const Duration(seconds: 4)).catchError((_) => http.Response('', 500));
    }
  }

  void addPlace(Place p) {
    places.add(p);
    myCustomPlaceIds.add(p.id);
    save();
    notifyListeners();

    // Instant push to backend for real-time reflection across devices
    if (!_isFlutterTest && _envApiToken.isNotEmpty) {
      http.post(
        Uri.parse('$serverBaseUrl/api/places'),
        headers: _authHeaders(),
        body: jsonEncode(p.toJson()),
      ).timeout(const Duration(seconds: 4)).catchError((_) => http.Response('', 500));
    }
  }

  // ---------------- 📍 LOCATION & DWELL DETECTION ----------------

  Future<bool> ensurePermission() async {
    if (!await Geolocator.isLocationServiceEnabled()) return false;
    var perm = await Geolocator.checkPermission();
    if (perm == LocationPermission.denied) {
      perm = await Geolocator.requestPermission();
    }
    return perm == LocationPermission.always || perm == LocationPermission.whileInUse;
  }

  Future<void> startWatch() async {
    if (!await ensurePermission()) return;
    await _tick();
    _timer?.cancel();
    _timer = Timer.periodic(const Duration(seconds: 30), (_) => _tick());
  }

  Future<void> _tick() async {
    try {
      myPos = await Geolocator.getCurrentPosition();
      _checkDwell();
      notifyListeners();
    } catch (_) {}
  }

  double? distanceTo(Place p) => myPos == null
      ? null
      : Geolocator.distanceBetween(myPos!.latitude, myPos!.longitude, p.lat, p.lng);

  void _checkDwell() {
    if (myPos == null) return;
    Place? near;
    double best = 150;
    for (final p in places) {
      final d = distanceTo(p)!;
      if (d < best) {
        best = d;
        near = p;
      }
    }
    if (near == null) {
      _dwellId = null;
      return;
    }
    if (_dwellId != near.id) {
      _dwellId = near.id;
      _dwellStart = DateTime.now();
      return;
    }
    if (!_prompted.contains(near.id) &&
        DateTime.now().difference(_dwellStart!) >= const Duration(minutes: 2)) {
      _prompted.add(near.id);
      onDwell?.call(near);
    }
  }

  @override
  void dispose() {
    _timer?.cancel();
    _syncTimer?.cancel();
    super.dispose();
  }
}

final store = AppStore();
