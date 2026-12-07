import 'dart:async';
import 'dart:convert';

import 'package:app_links/app_links.dart';
import 'package:file_picker/file_picker.dart';
import 'package:device_info_plus/device_info_plus.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:http/http.dart' as http;
import 'package:record/record.dart';
import 'package:url_launcher/url_launcher.dart';
import 'package:web_socket_channel/web_socket_channel.dart';
import 'app_strings.dart';

enum VoiceState {
  idle,
  uploading,
  connecting,
  listening,
  finishing,
  translating,
}

class VoiceController extends ChangeNotifier {
  static const defaultBackendUrl = 'https://ehospitalbackend.com/voice';

  VoiceController({String? backendUrl, http.Client? client})
    : baseUrl =
          backendUrl ??
          const String.fromEnvironment(
            'API_BASE_URL',
            defaultValue: defaultBackendUrl,
          ),
      _http = client ?? http.Client();

  static const _secureStorage = FlutterSecureStorage();
  static const _sessionTokenKey = 'doctor_session_token';
  static const _serverAddressKey = 'backend_address';
  String baseUrl;
  String _accessToken = '';
  String doctorPhone = '';
  String? authMessage;
  bool connected = false;
  bool saveToDatabase = true;
  String localeCode = 'en';
  Map<String, dynamic> whatsapp = {};
  final AudioRecorder _recorder = AudioRecorder();
  final http.Client _http;
  WebSocketChannel? _channel;
  StreamSubscription<dynamic>? _events;
  StreamSubscription<Uri>? _appLinks;
  StreamSubscription<Uint8List>? _audio;
  Completer<void>? _ready;
  Completer<void>? _microphoneDone;
  Timer? _finishTimer;
  Timer? _audioWatchdog;
  Future<void>? _closing;
  int _session = 0;
  int _audioBytesSent = 0;
  bool _disposed = false;
  bool _hasPersistedSession = false;
  StreamSubscription<Uint8List>? _assistantAudio;
  Completer<void>? _assistantAudioDone;
  final List<int> _assistantPcm = [];

  VoiceState state = VoiceState.idle;
  String sourceLanguage = 'fr';
  String targetLanguage = '';
  String transcript = '';
  String translation = '';
  // The provider may omit a no-op English -> English result. While waiting
  // for a real translation event, show the source text as a reversible
  // fallback; a later translation delta replaces it.
  bool _translationFallback = false;
  String? error;
  String? filename;
  Uint8List? _fileBytes;
  int maxUploadBytes = 20000000;

  bool get busy => state != VoiceState.idle;
  bool get hasFile => _fileBytes != null;
  static const targetLanguageNames = <String, String>{
    'en': 'English',
    'fr': 'French',
    'es': 'Spanish',
    'zh': 'Chinese',
    'ar': 'Arabic',
    'pt': 'Portuguese',
    'de': 'German',
    'ja': 'Japanese',
    'ko': 'Korean',
  };
  String get targetName => targetLanguageNames[targetLanguage] ?? 'Translation';
  String t(String text) => AppStrings.translate(localeCode, text);

  Future<void> initialize() async {
    try {
      final savedAddress = await _secureStorage.read(key: _serverAddressKey);
      final savedToken = await _secureStorage.read(key: _sessionTokenKey);
      if (savedAddress != null && validateAddress(savedAddress) == null) {
        baseUrl = savedAddress;
      }
      if (savedToken != null && savedToken.isNotEmpty) {
        _hasPersistedSession = true;
        await connectToBackend(baseUrl, savedToken);
        if (connected) await refreshWhatsappAccount();
      }
    } on PlatformException {
      error = t('Could not restore the secure sign-in session.');
      _notify();
    }
    if (!kIsWeb &&
        (defaultTargetPlatform == TargetPlatform.iOS ||
            defaultTargetPlatform == TargetPlatform.android)) {
      final links = AppLinks();
      try {
        final initialLink = await links.getInitialLink();
        if (initialLink != null) _handleAppLink(initialLink);
      } on PlatformException {
        error = t('Could not receive the WhatsApp signup return link.');
        _notify();
      }
      _appLinks = links.uriLinkStream.listen(
        _handleAppLink,
        onError: (Object error, StackTrace stackTrace) {
          this.error = t('Could not receive the WhatsApp signup return link.');
          _notify();
        },
      );
    }
  }

  void _handleAppLink(Uri uri) {
    final backend = Uri.tryParse(baseUrl);
    if (backend == null ||
        uri.scheme != 'https' ||
        uri.host != backend.host ||
        !uri.path.endsWith('/whatsapp/callback') ||
        uri.queryParameters['signup'] != 'complete') {
      return;
    }
    unawaited(refreshWhatsappAccount());
  }

  Future<void> requestOtp(String address, String phone) async {
    final problem = validateAddress(address);
    if (problem != null) {
      error = problem;
      _notify();
      return;
    }
    error = null;
    authMessage = null;
    _notify();
    try {
      final response = await _http
          .post(
            _url('/api/auth/otp/send', address: address.trim()),
            headers: const {'Content-Type': 'application/json'},
            body: jsonEncode({'phone': phone.trim()}),
          )
          .timeout(const Duration(seconds: 15));
      final body = _responseBody(response);
      baseUrl = address.trim();
      authMessage = body['message'] as String?;
    } on FormatException catch (e) {
      error = e.message;
    } on TimeoutException {
      error = t('The verification request took too long. Try again.');
    } catch (_) {
      error = t('Could not request a verification code. Check the server and try again.');
    }
    _notify();
  }

  Future<bool> verifyOtp(String address, String phone, String code) async {
    final problem = validateAddress(address);
    if (problem != null) {
      error = problem;
      _notify();
      return false;
    }
    error = null;
    authMessage = null;
    _notify();
    try {
      final response = await _http
          .post(
            _url('/api/auth/otp/verify', address: address.trim()),
            headers: const {'Content-Type': 'application/json'},
            body: jsonEncode({'phone': phone.trim(), 'code': code.trim()}),
          )
          .timeout(const Duration(seconds: 15));
      final body = _responseBody(response);
      final token = body['access_token'] as String?;
      if (token == null || token.isEmpty) {
        throw const FormatException('The server did not return a sign-in session.');
      }
      final success = await connectToBackend(
        address,
        token,
        persistSession: true,
      );
      if (success) {
        doctorPhone = body['phone'] as String? ?? phone.trim();
        await refreshWhatsappAccount();
      }
      return success;
    } on FormatException catch (e) {
      error = e.message;
    } on TimeoutException {
      error = t('The verification request took too long. Try again.');
    } catch (_) {
      error = t('Could not verify the code. Check the server and try again.');
    }
    _notify();
    return false;
  }

  void setLocale(String value) {
    if (!{'en', 'fr', 'ar'}.contains(value)) return;
    localeCode = value;
    _notify();
  }

  Future<void> setSaveToDatabase(bool enabled) async {
    if (!connected || busy) return;
    final previous = saveToDatabase;
    saveToDatabase = enabled;
    error = null;
    _notify();
    try {
      final response = await _http
          .post(
            _url('/api/settings/save-to-database'),
            headers: {..._headers, 'Content-Type': 'application/json'},
            body: jsonEncode({'enabled': enabled}),
          )
          .timeout(const Duration(seconds: 10));
      final body = _responseBody(response);
      saveToDatabase = body['save_to_database'] == true;
    } catch (_) {
      saveToDatabase = previous;
      error = t(
        'Could not update the database setting. Check the connection and try again.',
      );
    }
    _notify();
  }

  void _notify() {
    if (!_disposed) notifyListeners();
  }

  Future<void> setTarget(String value) async {
    if (busy) return;
    targetLanguage = value;
    // The source transcript is independent of whether or how it is translated.
    translation = '';
    _translationFallback = false;
    error = null;
    final text = transcript.trim();
    if (value.isEmpty || text.isEmpty || !connected) {
      _notify();
      return;
    }
    state = VoiceState.translating;
    _notify();
    try {
      final response = await _http
          .post(
            _url('/api/translate'),
            headers: {..._headers, 'Content-Type': 'application/json'},
            body: jsonEncode({'text': text, 'target_language': value}),
          )
          .timeout(const Duration(minutes: 2));
      final body = _responseBody(response);
      translation = body['translation'] as String? ?? '';
    } on FormatException catch (e) {
      error = e.message;
    } on TimeoutException {
      error = t('Translation took too long. Try again.');
    } catch (_) {
      error = t(
        'Could not translate this transcript. Check the connection and try again.',
      );
    } finally {
      state = VoiceState.idle;
      _notify();
    }
  }

  void setSourceLanguage(String value) {
    if (busy || !{'en', 'fr'}.contains(value)) return;
    sourceLanguage = value;
    transcript = '';
    translation = '';
    _translationFallback = false;
    error = null;
    _notify();
  }

  Uri _url(String path, {String? address}) {
    final base = Uri.parse(address ?? baseUrl);
    final basePath = base.path.endsWith('/') ? base.path : '${base.path}/';
    final relativePath = path.startsWith('/') ? path.substring(1) : path;
    return base.replace(path: '$basePath$relativePath');
  }

  Map<String, String> get _headers => {'Authorization': 'Bearer $_accessToken'};

  Future<Map<String, String>> _clientMetadata() async {
    final metadata = <String, String>{
      'client_platform': kIsWeb
          ? 'web'
          : defaultTargetPlatform.name.toLowerCase(),
      'client_app_version': '3.0.0+1',
    };
    final deviceInfo = DeviceInfoPlugin();
    if (kIsWeb) {
      final info = await deviceInfo.webBrowserInfo;
      metadata['client_os_version'] = info.platform ?? '';
      return metadata;
    }
    switch (defaultTargetPlatform) {
      case TargetPlatform.iOS:
        final info = await deviceInfo.iosInfo;
        metadata['client_os_version'] = info.systemVersion;
        metadata['client_device_model'] = info.model;
        metadata['client_is_simulator'] = (!info.isPhysicalDevice).toString();
      case TargetPlatform.android:
        final info = await deviceInfo.androidInfo;
        metadata['client_os_version'] = info.version.release;
        metadata['client_device_model'] = '${info.manufacturer} ${info.model}'
            .trim();
        metadata['client_is_simulator'] = (!info.isPhysicalDevice).toString();
      case TargetPlatform.macOS:
        final info = await deviceInfo.macOsInfo;
        metadata['client_os_version'] = info.osRelease;
        metadata['client_device_model'] = info.model;
      default:
        break;
    }
    return metadata..removeWhere((key, value) => value.isEmpty);
  }

  static String? validateAddress(String address) {
    final uri = Uri.tryParse(address.trim());
    if (uri == null ||
        uri.host.isEmpty ||
        uri.userInfo.isNotEmpty ||
        uri.hasQuery ||
        uri.hasFragment) {
      return 'Enter a server address such as https://voice.example.com.';
    }
    final local =
        uri.host == 'localhost' ||
        uri.host == '127.0.0.1' ||
        uri.host == '::1' ||
        uri.host.endsWith('.local');
    final privateIpv4 = _isPrivateIpv4(uri.host);
    if (uri.scheme != 'https' &&
        !(kDebugMode && (local || privateIpv4) && uri.scheme == 'http')) {
      return 'Use HTTPS for your server. Debug builds also allow localhost, private LAN IPs, or a .local address.';
    }
    return null;
  }

  static bool _isPrivateIpv4(String host) {
    final parts = host.split('.');
    if (parts.length != 4) return false;
    final values = <int>[];
    for (final part in parts) {
      final value = int.tryParse(part);
      if (value == null || value < 0 || value > 255) return false;
      values.add(value);
    }
    return values[0] == 10 ||
        (values[0] == 172 && values[1] >= 16 && values[1] <= 31) ||
        (values[0] == 192 && values[1] == 168);
  }

  Future<bool> connectToBackend(
    String address,
    String accessToken, {
    bool persistSession = false,
  }) async {
    if (busy) return false;
    final problem = validateAddress(address);
    if (problem != null || accessToken.trim().isEmpty) {
      error = problem ?? 'Enter your app access token.';
      _notify();
      return false;
    }
    try {
      final response = await _http
          .get(
            _url('/api/config', address: address.trim()),
            headers: {'Authorization': 'Bearer ${accessToken.trim()}'},
          )
          .timeout(const Duration(seconds: 10));
      final body = _responseBody(response);
      if (_disposed) return false;
      if (!{'3.0.0', '3.3.0'}.contains(body['version'])) {
        throw const FormatException(
          'Connect to the v3 backend. This server uses another version.',
        );
      }
      if (persistSession) {
        await _secureStorage.write(key: _sessionTokenKey, value: accessToken.trim());
        await _secureStorage.write(key: _serverAddressKey, value: address.trim());
        _hasPersistedSession = true;
      }
      baseUrl = address.trim();
      _accessToken = accessToken.trim();
      connected = true;
      maxUploadBytes = (body['max_upload_bytes'] as num).toInt();
      whatsapp = body['whatsapp'] as Map<String, dynamic>;
      saveToDatabase = body['save_to_database'] != false;
      transcript = '';
      translation = '';
      _translationFallback = false;
      error = null;
      _notify();
      return true;
    } on FormatException catch (e) {
      error = e.message;
    } catch (_) {
      error =
          'Cannot connect. Check the server address, HTTPS certificate and network.';
    }
    _notify();
    return false;
  }

  Map<String, dynamic> _responseBody(http.Response response) {
    Map<String, dynamic> body;
    try {
      body = jsonDecode(response.body) as Map<String, dynamic>;
    } catch (_) {
      throw const FormatException(
        'The server returned an unreadable response. Check its address.',
      );
    }
    if (response.statusCode != 200) {
      throw FormatException(body['error'] as String? ?? 'The request failed.');
    }
    return body;
  }

  Future<Map<String, dynamic>> fetchInbox() async => _responseBody(
    await _http
        .get(_url('/api/whatsapp/messages'), headers: _headers)
        .timeout(const Duration(seconds: 15)),
  );

  Future<void> inboxAction(String action, String id) async {
    _responseBody(
      await _http
          .post(
            _url('/api/whatsapp/$action'),
            headers: {..._headers, 'Content-Type': 'application/json'},
            body: jsonEncode({'id': id}),
          )
          .timeout(const Duration(seconds: 15)),
    );
  }

  Future<Map<String, dynamic>> assistantMessage(
    String message,
    List<Map<String, String>> history,
  ) async => _responseBody(
    await _http
        .post(
          _url('/api/whatsapp/assistant/message'),
          headers: {..._headers, 'Content-Type': 'application/json'},
          body: jsonEncode({'message': message, 'history': history}),
        )
        .timeout(const Duration(seconds: 60)),
  );

  Future<void> startAssistantRecording() async {
    if (!connected || busy || await _recorder.isRecording()) {
      throw const FormatException('The microphone is currently in use.');
    }
    if (!await _recorder.hasPermission()) {
      throw const FormatException('Microphone permission was denied.');
    }
    _assistantPcm.clear();
    final stream = await _recorder.startStream(
      const RecordConfig(
        encoder: AudioEncoder.pcm16bits,
        sampleRate: 24000,
        numChannels: 1,
        autoGain: true,
        echoCancel: true,
        noiseSuppress: true,
      ),
    );
    final done = Completer<void>();
    _assistantAudioDone = done;
    _assistantAudio = stream.listen(
      _assistantPcm.addAll,
      onDone: () {
        if (!done.isCompleted) done.complete();
      },
      onError: (Object error, StackTrace stack) {
        if (!done.isCompleted) done.completeError(error, stack);
      },
    );
  }

  Future<Uint8List> stopAssistantRecording() async {
    await _recorder.stop();
    await _assistantAudioDone?.future.timeout(const Duration(seconds: 5));
    await _assistantAudio?.cancel();
    _assistantAudio = null;
    _assistantAudioDone = null;
    final pcm = Uint8List.fromList(_assistantPcm);
    _assistantPcm.clear();
    if (pcm.isEmpty) throw const FormatException('The recording is empty.');
    final header = ByteData(44)
      ..setUint8(0, 82)
      ..setUint8(1, 73)
      ..setUint8(2, 70)
      ..setUint8(3, 70)
      ..setUint32(4, pcm.length + 36, Endian.little)
      ..setUint8(8, 87)
      ..setUint8(9, 65)
      ..setUint8(10, 86)
      ..setUint8(11, 69)
      ..setUint8(12, 102)
      ..setUint8(13, 109)
      ..setUint8(14, 116)
      ..setUint8(15, 32)
      ..setUint32(16, 16, Endian.little)
      ..setUint16(20, 1, Endian.little)
      ..setUint16(22, 1, Endian.little)
      ..setUint32(24, 24000, Endian.little)
      ..setUint32(28, 48000, Endian.little)
      ..setUint16(32, 2, Endian.little)
      ..setUint16(34, 16, Endian.little)
      ..setUint8(36, 100)
      ..setUint8(37, 97)
      ..setUint8(38, 116)
      ..setUint8(39, 97)
      ..setUint32(40, pcm.length, Endian.little);
    return Uint8List.fromList([...header.buffer.asUint8List(), ...pcm]);
  }

  Future<void> cancelAssistantRecording() async {
    await _assistantAudio?.cancel();
    _assistantAudio = null;
    _assistantAudioDone = null;
    if (await _recorder.isRecording()) await _recorder.cancel();
    _assistantPcm.clear();
  }

  Future<String> transcribeAssistantRecording(Uint8List wav) async {
    final request =
        http.MultipartRequest('POST', _url('/api/assistant/transcribe'))
          ..headers.addAll(_headers)
          ..files.add(
            http.MultipartFile.fromBytes(
              'file',
              wav,
              filename: 'recording.wav',
            ),
          );
    final response = await _http
        .send(request)
        .then(http.Response.fromStream)
        .timeout(const Duration(seconds: 90));
    final body = jsonDecode(response.body) as Map<String, dynamic>;
    if (response.statusCode != 200 || body['success'] != true) {
      throw FormatException(
        body['error'] as String? ?? 'Transcription failed.',
      );
    }
    return body['transcript'] as String? ?? '';
  }

  Future<Map<String, dynamic>> assistantActivity() async => _responseBody(
    await _http
        .get(_url('/api/whatsapp/assistant/activity'), headers: _headers)
        .timeout(const Duration(seconds: 15)),
  );

  Future<List<Map<String, dynamic>>> approvedScheduleTemplates() async {
    final body = _responseBody(
      await _http
          .get(_url('/api/whatsapp/schedules/templates'), headers: _headers)
          .timeout(const Duration(seconds: 20)),
    );
    return (body['templates'] as List).cast<Map<String, dynamic>>();
  }

  Future<List<Map<String, dynamic>>> scheduledMessages() async {
    final body = _responseBody(
      await _http
          .get(_url('/api/whatsapp/schedules'), headers: _headers)
          .timeout(const Duration(seconds: 15)),
    );
    return (body['schedules'] as List).cast<Map<String, dynamic>>();
  }

  Future<Map<String, dynamic>> createScheduledMessage({
    required List<String> recipients,
    required String templateName,
    required String templateLanguage,
    required List<String> templateParameters,
    required String scheduledTime,
    String timezone = 'America/Toronto',
  }) async => _responseBody(
    await _http
        .post(
          _url('/api/whatsapp/schedules'),
          headers: {..._headers, 'Content-Type': 'application/json'},
          body: jsonEncode({
            'recipients': recipients,
            'template_name': templateName,
            'template_language': templateLanguage,
            'template_parameters': templateParameters,
            'scheduled_time': scheduledTime,
            'timezone': timezone,
          }),
        )
        .timeout(const Duration(seconds: 30)),
  );

  Future<void> sendFollowup(String taskId) async => _responseBody(
    await _http
        .post(
          _url('/api/whatsapp/followups/send'),
          headers: {..._headers, 'Content-Type': 'application/json'},
          body: jsonEncode({'task_id': taskId}),
        )
        .timeout(const Duration(seconds: 45)),
  );

  Future<void> recordContactConsent(
    String contactId,
    String consent,
    String source,
  ) async => _responseBody(
    await _http
        .post(
          _url('/api/whatsapp/contacts/consent'),
          headers: {..._headers, 'Content-Type': 'application/json'},
          body: jsonEncode({
            'id': contactId,
            'consent': consent,
            'source': source,
          }),
        )
        .timeout(const Duration(seconds: 15)),
  );

  Future<void> completeFollowup(String taskId) async => _responseBody(
    await _http
        .post(
          _url('/api/whatsapp/followups/complete'),
          headers: {..._headers, 'Content-Type': 'application/json'},
          body: jsonEncode({'id': taskId}),
        )
        .timeout(const Duration(seconds: 15)),
  );

  Future<void> disconnect() async {
    if (busy) return;
    if (_hasPersistedSession) {
      try {
        await _secureStorage.delete(key: _sessionTokenKey);
        _hasPersistedSession = false;
      } on PlatformException {
        error = t('Could not clear the secure sign-in session.');
        _notify();
        return;
      }
    }
    _accessToken = '';
    doctorPhone = '';
    connected = false;
    whatsapp = {};
    _fileBytes = null;
    filename = null;
    transcript = '';
    translation = '';
    _translationFallback = false;
    error = null;
    authMessage = null;
    _notify();
  }

  Future<void> loadConfig() async {
    if (!connected) return;
    try {
      final response = await _http
          .get(_url('/api/config'), headers: _headers)
          .timeout(const Duration(seconds: 5));
      if (response.statusCode == 200) {
        maxUploadBytes = (jsonDecode(response.body)['max_upload_bytes'] as num)
            .toInt();
        saveToDatabase = jsonDecode(response.body)['save_to_database'] != false;
        _notify();
      }
    } catch (_) {
      // Picking a file still works offline. Upload gives a visible connection error.
    }
  }

  Future<void> startWhatsappSignup() async {
    error = null;
    _notify();
    try {
      final response = await _http
          .post(_url('/api/whatsapp/signup/session'), headers: _headers)
          .timeout(const Duration(seconds: 15));
      final body = _responseBody(response);
      final url = Uri.tryParse(body['signup_url'] as String? ?? '');
      if (url == null || url.scheme != 'https' || url.host.isEmpty) {
        throw const FormatException(
          'The server returned an invalid Meta signup link.',
        );
      }
      if (!await launchUrl(url, mode: LaunchMode.externalApplication)) {
        throw const FormatException('Could not open the Meta signup page.');
      }
    } on FormatException catch (e) {
      error = e.message;
    } on TimeoutException {
      error = t('The signup request took too long. Try again.');
    } catch (_) {
      error = t(
        'Could not start WhatsApp signup. Check the connection and try again.',
      );
    }
    _notify();
  }

  Future<void> refreshWhatsappAccount() async {
    if (!connected) return;
    try {
      final response = await _http
          .get(_url('/api/whatsapp/account'), headers: _headers)
          .timeout(const Duration(seconds: 10));
      final body = _responseBody(response);
      whatsapp = {
        ...whatsapp,
        'doctor_account_connected': body['connected'] == true,
        'doctor_phone_number': body['display_phone_number'] as String? ?? '',
      };
    } on FormatException catch (e) {
      error = e.message;
    } on TimeoutException {
      error = t('Could not refresh the WhatsApp account status.');
    } catch (_) {
      error = t('Could not refresh the WhatsApp account status.');
    }
    _notify();
  }

  Future<void> disconnectWhatsappAccount() async {
    if (!connected) return;
    try {
      final response = await _http
          .post(
            _url('/api/whatsapp/account/disconnect'),
            headers: _headers,
          )
          .timeout(const Duration(seconds: 10));
      _responseBody(response);
      whatsapp = {
        ...whatsapp,
        'doctor_account_connected': false,
        'doctor_phone_number': '',
      };
      error = null;
    } on FormatException catch (e) {
      error = e.message;
    } on TimeoutException {
      error = t('Could not disconnect the WhatsApp account. Try again.');
    } catch (_) {
      error = t('Could not disconnect the WhatsApp account. Try again.');
    }
    _notify();
  }

  Future<void> pickFile() async {
    if (busy) return;
    try {
      final file = await FilePicker.pickFile(
        type: FileType.custom,
        allowedExtensions: ['ogg', 'opus', 'mp3', 'wav', 'm4a', 'webm'],
      );
      if (file == null || _disposed) return;
      final size = await file.length();
      if (size == null || size <= 0 || size > maxUploadBytes) {
        throw FormatException(
          'Choose a nonempty audio file under ${maxUploadBytes ~/ 1000000} MB.',
        );
      }
      final bytes = await file.readAsBytes();
      if (bytes.isEmpty || bytes.length > maxUploadBytes) {
        throw const FormatException('This audio file is empty or too large.');
      }
      _fileBytes = bytes;
      filename = file.name;
      transcript = '';
      translation = '';
      _translationFallback = false;
      error = null;
    } on FormatException catch (e) {
      error = e.message;
    } catch (_) {
      error =
          'Could not read the file. Try exporting the original voice note again.';
    }
    _notify();
  }

  Future<void> upload() async {
    if (busy || _fileBytes == null || !connected) return;
    state = VoiceState.uploading;
    transcript = '';
    translation = '';
    _translationFallback = false;
    error = null;
    _notify();
    try {
      final request = http.MultipartRequest('POST', _url('/api/transcribe'))
        ..headers.addAll(_headers)
        ..fields['source_language'] = sourceLanguage
        ..fields['target_language'] = targetLanguage
        ..files.add(
          http.MultipartFile.fromBytes('file', _fileBytes!, filename: filename),
        );
      request.fields.addAll(await _clientMetadata());
      final response = await _http
          .send(request)
          .then(http.Response.fromStream)
          .timeout(const Duration(minutes: 4));
      final body = jsonDecode(response.body) as Map<String, dynamic>;
      if (response.statusCode != 200 || body['success'] != true) {
        throw FormatException(body['error'] as String? ?? 'The upload failed.');
      }
      transcript = body['transcript'] as String? ?? '';
      translation = body['translation'] as String? ?? '';
      if (targetLanguage == 'en' && translation.trim().isEmpty) {
        translation = transcript;
      }
      _translationFallback = false;
      error = body['translation_error'] as String?;
    } on FormatException catch (e) {
      error = e.message;
    } on TimeoutException {
      error = 'The upload timed out. Try a shorter recording.';
    } catch (_) {
      error =
          'Cannot reach the backend at $baseUrl. Start FastAPI and check the address.';
    } finally {
      state = VoiceState.idle;
      _notify();
    }
  }

  Future<void> start() async {
    if (busy || !connected) return;
    await _closing;
    final current = ++_session;
    state = VoiceState.connecting;
    transcript = '';
    translation = '';
    _translationFallback = false;
    error = null;
    _notify();
    try {
      if (!await _recorder.hasPermission()) {
        throw const FormatException(
          'Microphone permission was denied. Allow it in your browser or device settings.',
        );
      }
      if (_disposed || current != _session) return;
      final uri = _url('/api/live').replace(
        scheme: Uri.parse(baseUrl).scheme == 'https' ? 'wss' : 'ws',
        queryParameters: {
          'source_language': sourceLanguage,
          'target_language': targetLanguage,
          ...await _clientMetadata(),
        },
      );
      final channel = WebSocketChannel.connect(uri);
      _channel = channel;
      await channel.ready.timeout(const Duration(seconds: 15));
      channel.sink.add(jsonEncode({'type': 'auth', 'token': _accessToken}));
      final ready = Completer<void>();
      _ready = ready;
      _events = channel.stream.listen(
        (raw) {
          if (_disposed || current != _session) return;
          try {
            final event = jsonDecode(raw as String) as Map<String, dynamic>;
            switch (event['type']) {
              case 'ready':
                if (!ready.isCompleted) ready.complete();
                break;
              case 'source.delta':
                transcript += event['delta'] as String? ?? '';
                if (targetLanguage == 'en' &&
                    (_translationFallback || translation.trim().isEmpty)) {
                  translation = transcript;
                  _translationFallback = true;
                }
                break;
              case 'source.final':
                // The provider can revise partial words when it commits the
                // audio turn. Replace the incremental value with that final
                // transcript so the original panel stays accurate.
                transcript = event['transcript'] as String? ?? transcript;
                if (targetLanguage == 'en' &&
                    (_translationFallback || translation.trim().isEmpty)) {
                  translation = transcript;
                  _translationFallback = true;
                }
                break;
              case 'translation.delta':
                if (_translationFallback) {
                  translation = '';
                  _translationFallback = false;
                }
                translation += event['delta'] as String? ?? '';
                break;
              case 'error':
                _fail(
                  event['message'] as String? ?? 'Live translation failed.',
                );
                break;
              case 'done':
                if (targetLanguage == 'en' &&
                    translation.trim().isEmpty &&
                    transcript.trim().isNotEmpty) {
                  translation = transcript;
                }
                unawaited(_close());
                break;
            }
            _notify();
          } catch (_) {
            _fail('Received an invalid live response. Please start again.');
          }
        },
        onError: (Object _) {
          _fail('Live connection failed. Check the backend and start again.');
        },
        onDone: () {
          if (current == _session && busy) {
            _fail(
              'The connection ended before processing finished. Your displayed text is kept.',
            );
          }
        },
      );
      await ready.future.timeout(const Duration(seconds: 30));
      if (_disposed || current != _session) return;
      final stream = await _recorder.startStream(
        const RecordConfig(
          encoder: AudioEncoder.pcm16bits,
          sampleRate: 24000,
          numChannels: 1,
          autoGain: true,
          echoCancel: true,
          noiseSuppress: true,
        ),
      );
      if (_disposed || current != _session) {
        await _recorder.stop();
        return;
      }
      final microphoneDone = Completer<void>();
      _microphoneDone = microphoneDone;
      _audioBytesSent = 0;
      _audio = stream.listen(
        (chunk) {
          // Keep silence: the interpreter needs phrase boundaries too.
          if (current != _session) return;
          if (chunk.isNotEmpty) {
            _audioBytesSent += chunk.length;
            _audioWatchdog?.cancel();
            _audioWatchdog = null;
          }
          for (var offset = 0; offset < chunk.length; offset += 4800) {
            final end = offset + 4800 < chunk.length
                ? offset + 4800
                : chunk.length;
            channel.sink.add(Uint8List.sublistView(chunk, offset, end));
          }
        },
        onError: (Object _) {
          _fail(
            'The microphone stream failed. Check microphone permissions and retry.',
          );
        },
        onDone: () {
          if (!microphoneDone.isCompleted) microphoneDone.complete();
          if (current == _session && state == VoiceState.listening) {
            _fail('The microphone stopped unexpectedly. Please start again.');
          }
        },
      );
      state = VoiceState.listening;
      _audioWatchdog = Timer(const Duration(seconds: 5), () {
        if (current == _session &&
            state == VoiceState.listening &&
            _audioBytesSent == 0) {
          _fail(
            'No microphone audio was captured. On iOS Simulator choose Features > Audio Input > Mac, or check microphone permission.',
          );
        }
      });
      _notify();
    } on FormatException catch (e) {
      _fail(e.message);
    } on TimeoutException {
      _fail(
        'Live translation took too long to connect. Check the backend and API access.',
      );
    } catch (_) {
      if (error == null) {
        _fail(
          'Could not start live translation. Check microphone access and the backend.',
        );
      }
    }
  }

  Future<void> stop() async {
    if (state != VoiceState.listening) return;
    state = VoiceState.finishing;
    _notify();
    try {
      await _recorder.stop();
      await _microphoneDone?.future.timeout(const Duration(seconds: 5));
      await _audio?.cancel();
      _audio = null;
      if (state != VoiceState.finishing) return;
      _channel?.sink.add(jsonEncode({'type': 'stop'}));
      _finishTimer = Timer(const Duration(seconds: 35), () {
        _fail(
          'The last words could not be confirmed. Your displayed text is kept.',
        );
      });
    } catch (_) {
      _fail('Could not finish the recording. Your displayed text is kept.');
    }
  }

  Future<void> suspend() async {
    if (state == VoiceState.connecting) {
      _fail('Recording was interrupted. Return to the app and start again.');
    } else {
      await stop();
    }
  }

  void _fail(String message) {
    error = message;
    final ready = _ready;
    if (ready != null && !ready.isCompleted) {
      ready.completeError(FormatException(message));
    }
    unawaited(_close());
    _notify();
  }

  Future<void> _close() {
    if (_closing != null) return _closing!;
    _session++;
    _finishTimer?.cancel();
    _audioWatchdog?.cancel();
    _audioWatchdog = null;
    final audio = _audio;
    final events = _events;
    final channel = _channel;
    _audio = null;
    _events = null;
    _channel = null;
    _ready = null;
    _closing =
        () async {
          try {
            await _recorder.stop();
          } catch (_) {
            /* Already stopped. */
          }
          await audio?.cancel();
          await events?.cancel();
          await channel?.sink.close();
          state = VoiceState.idle;
          _notify();
        }().whenComplete(() {
          _closing = null;
        });
    return _closing!;
  }

  @override
  void dispose() {
    _disposed = true;
    unawaited(_appLinks?.cancel());
    _http.close();
    unawaited(_close().whenComplete(_recorder.dispose));
    super.dispose();
  }
}
