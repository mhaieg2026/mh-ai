import 'dart:async';

import 'package:flutter/material.dart';
import 'package:http/http.dart' as http;
import 'package:url_launcher/url_launcher.dart';
import 'package:webview_flutter/webview_flutter.dart';

/// MH AI على الموبايل: الموقع نفسه في هيكل أصلي.
///
/// كل ميزة في تطبيق الويب (المحادثات، الشريط الجانبي، المهام، الحسابات)، فالهيكل
/// ده معناه إن أي ميزة جديدة توصل للموبايل لحظة نشرها.
///
/// الاستضافة المجانية بتنام بعد ~١٥ دقيقة سكون، وأول طلب بعدها بياخد لحد ٥٠
/// ثانية. عشان كده التطبيق مش بيعتمد على الصفحة بس: بيسأل /health الأول، وبيوري
/// للمستخدم إن السيرفر بيصحى، وبيعيد المحاولة لوحده، وبعد كده يحمّل الموقع. ولو
/// الصفحة نفسها فشلت، بيوري شاشة فيها زرار «جرّب تاني» بدل شاشة بيضا.
const String kAppUrl = 'https://mh-ai-dd2a.onrender.com';
const String kHealthUrl = '$kAppUrl/health';
const Color kInk = Color(0xFF0E0F12);
const Color kGold = Color(0xFFC9A227);

/// صفحة واحدة في التطبيق: لو اللينك بره الموقع، بيتفتح برا.
bool _isOurs(Uri uri) =>
    uri.host == Uri.parse(kAppUrl).host ||
    uri.host.endsWith('onrender.com');

void main() => runApp(const MhAiApp());

class MhAiApp extends StatelessWidget {
  const MhAiApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'MH AI',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        brightness: Brightness.dark,
        scaffoldBackgroundColor: kInk,
        colorScheme: ColorScheme.fromSeed(
          seedColor: kGold,
          brightness: Brightness.dark,
        ),
      ),
      home: const WebShell(),
    );
  }
}

class WebShell extends StatefulWidget {
  const WebShell({super.key});

  @override
  State<WebShell> createState() => _WebShellState();
}

enum Phase { waking, loading, ready, failed }

class _WebShellState extends State<WebShell> {
  late final WebViewController _controller;
  Phase _phase = Phase.waking;
  String _note = 'بصحّي السيرفر… أول فتحة ممكن تاخد لحد دقيقة.';
  int _attempt = 0;
  bool _blankChecked = false;
  Timer? _watchdog;

  @override
  void initState() {
    super.initState();
    _controller = WebViewController()
      ..setJavaScriptMode(JavaScriptMode.unrestricted)
      ..setBackgroundColor(kInk)
      ..setNavigationDelegate(
        NavigationDelegate(
          onPageStarted: (_) {
            if (mounted) {
              setState(() {
                _phase = Phase.loading;
                _note = 'بفتح MH AI…';
              });
            }
            _startWatchdog();
          },
          onPageFinished: (_) async {
            _watchdog?.cancel();
            if (mounted) setState(() => _phase = Phase.ready);
            await _checkNotBlank();
          },
          onWebResourceError: (error) {
            // Only a failed main-frame load is worth showing; a stray
            // sub-resource must not blank the page.
            if (error.isForMainFrame ?? true) {
              _fail('مش قادر أحمّل الصفحة (${error.errorType?.name ?? 'خطأ'}).');
            }
          },
          onNavigationRequest: (request) {
            final uri = Uri.tryParse(request.url);
            if (uri == null) return NavigationDecision.navigate;
            if (request.url.startsWith('http') && _isOurs(uri)) {
              return NavigationDecision.navigate;
            }
            // A map, a phone number, a link to another site: hand it to the
            // phone instead of trapping the user inside our page.
            if (request.url.startsWith('http') ||
                request.url.startsWith('geo:') ||
                request.url.startsWith('mailto:') ||
                request.url.startsWith('tel:') ||
                request.url.startsWith('whatsapp:')) {
              launchUrl(uri, mode: LaunchMode.externalApplication);
              return NavigationDecision.prevent;
            }
            return NavigationDecision.navigate;
          },
        ),
      );
    _boot();
  }

  @override
  void dispose() {
    _watchdog?.cancel();
    super.dispose();
  }

  void _startWatchdog() {
    _watchdog?.cancel();
    // The free server can take ~50s to wake; give it 75s before calling it a
    // failure, then retry on our own rather than leaving a spinner forever.
    _watchdog = Timer(const Duration(seconds: 75), () {
      if (mounted && _phase != Phase.ready) _fail('السيرفر اتأخر في الرد.');
    });
  }

  Future<void> _boot() async {
    setState(() {
      _phase = Phase.waking;
      _note = 'بصحّي السيرفر… أول فتحة ممكن تاخد لحد دقيقة.';
    });
    // The free server can take a minute to wake, and GitHub's keepalive can be
    // late. So this keeps trying for as long as the user is on the waking
    // screen instead of giving up after three attempts and looking broken.
    var attempt = 0;
    while (mounted && _phase == Phase.waking) {
      attempt++;
      try {
        final response = await http
            .get(Uri.parse(kHealthUrl))
            .timeout(const Duration(seconds: 30));
        if (response.statusCode == 200) {
          if (!mounted) return;
          setState(() {
            _phase = Phase.loading;
            _note = 'بفتح MH AI…';
          });
          _startWatchdog();
          await _controller.loadRequest(Uri.parse(kAppUrl));
          return;
        }
      } catch (_) {
        // A sleeping server closes the socket; that is what the retry is for.
      }
      if (!mounted) return;
      setState(() => _note = 'السيرفر لسه صاحي بالعافية… بحاول تاني (محاولة $attempt).');
      await Future<void>.delayed(const Duration(seconds: 3));
    }
  }

  /// A page that loads with nothing in it looks exactly like a broken app.
  /// Ask the page how much text it has; if the answer is "almost none", show
  /// the retry screen instead of a blank white area.
  Future<void> _checkNotBlank() async {
    if (_blankChecked) return;
    _blankChecked = true;
    await Future<void>.delayed(const Duration(milliseconds: 1500));
    if (!mounted) return;
    try {
      final raw = await _controller.runJavaScriptReturningResult(
        'document.body ? document.body.innerText.trim().length : 0',
      );
      final count = int.tryParse(raw.toString().replaceAll('"', '')) ?? 0;
      if (count < 20) _fail('الصفحة فتحت فاضية.');
    } catch (_) {
      // If the page cannot answer, the normal screen is already showing.
    }
  }

  void _fail(String reason) {
    _watchdog?.cancel();
    if (mounted) {
      setState(() {
        _phase = Phase.failed;
        _note = reason;
      });
    }
  }

  Future<void> _reload() async {
    _attempt++;
    _blankChecked = false;
    setState(() => _phase = Phase.waking);
    await _boot();
  }

  @override
  Widget build(BuildContext context) {
    if (_phase == Phase.failed) {
      return Scaffold(
        body: Center(
          child: Padding(
            padding: const EdgeInsets.all(28),
            child: Column(
              mainAxisAlignment: MainAxisAlignment.center,
              children: [
                const Icon(Icons.wifi_off_rounded, size: 42, color: kGold),
                const SizedBox(height: 14),
                const Text(
                  'مش قادر أوصل لـ MH AI دلوقتي.',
                  textAlign: TextAlign.center,
                  style: TextStyle(color: Color(0xFFEDEAE3), fontSize: 17, height: 1.7),
                ),
                const SizedBox(height: 6),
                Text(
                  '$_note\nاتأكد من النت وجرّب تاني.',
                  textAlign: TextAlign.center,
                  style: const TextStyle(color: Color(0xFF9A9BA3), fontSize: 13, height: 1.7),
                ),
                const SizedBox(height: 16),
                FilledButton(
                  onPressed: _reload,
                  style: FilledButton.styleFrom(
                    backgroundColor: kGold,
                    foregroundColor: kInk,
                  ),
                  child: const Text('جرّب تاني'),
                ),
                const SizedBox(height: 8),
                TextButton(
                  onPressed: () => launchUrl(
                    Uri.parse(kAppUrl),
                    mode: LaunchMode.externalApplication,
                  ),
                  child: const Text(
                    'افتح في المتصفح',
                    style: TextStyle(color: kGold),
                  ),
                ),
              ],
            ),
          ),
        ),
      );
    }
    return Scaffold(
      body: SafeArea(
        child: Stack(
          children: [
            WebViewWidget(controller: _controller),
            if (_phase != Phase.ready)
              Container(
                color: kInk,
                alignment: Alignment.center,
                child: Column(
                  mainAxisAlignment: MainAxisAlignment.center,
                  children: [
                    const Text(
                      'MH',
                      style: TextStyle(
                        color: kGold,
                        fontSize: 34,
                        fontWeight: FontWeight.w700,
                        letterSpacing: 2,
                      ),
                    ),
                    const SizedBox(height: 18),
                    const SizedBox(
                      width: 26,
                      height: 26,
                      child: CircularProgressIndicator(strokeWidth: 2.4, color: kGold),
                    ),
                    const SizedBox(height: 16),
                    Padding(
                      padding: const EdgeInsets.symmetric(horizontal: 34),
                      child: Text(
                        _note,
                        textAlign: TextAlign.center,
                        style: const TextStyle(
                          color: Color(0xFF9A9BA3),
                          fontSize: 13,
                          height: 1.7,
                        ),
                      ),
                    ),
                    if (_attempt > 0)
                      TextButton(
                        onPressed: _reload,
                        child: const Text('جرّب تاني'),
                      ),
                    TextButton(
                      onPressed: () => launchUrl(
                        Uri.parse(kAppUrl),
                        mode: LaunchMode.externalApplication,
                      ),
                      child: const Text(
                        'افتح في المتصفح',
                        style: TextStyle(color: kGold),
                      ),
                    ),
                  ],
                ),
              ),
          ],
        ),
      ),
    );
  }
}
