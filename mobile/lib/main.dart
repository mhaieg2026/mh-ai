import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:http/http.dart' as http;

/// Base URL of the MH AI backend.
/// Build with:  flutter build apk --dart-define=API_BASE=https://your-app.hf.space
/// The default points at the local dev server as seen from the Android emulator.
const String apiBase = String.fromEnvironment(
  'API_BASE',
  defaultValue: 'http://10.0.2.2:8000',
);

const gold = Color(0xFFC9A24A);
const ink = Color(0xFF101114);
const ivory = Color(0xFFF5F1E8);
const card = Color(0xFF191A1F);
const line = Color(0xFF2A2B33);
const muted = Color(0xFF777777);

void main() => runApp(const MhAiApp());

class MhAiApp extends StatelessWidget {
  const MhAiApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      debugShowCheckedModeBanner: false,
      title: 'MH AI',
      theme: ThemeData(
        brightness: Brightness.dark,
        scaffoldBackgroundColor: ink,
        colorScheme: ColorScheme.fromSeed(seedColor: gold, brightness: Brightness.dark),
        useMaterial3: true,
        fontFamily: 'Roboto',
      ),
      locale: const Locale('ar'),
      home: const ChatScreen(),
    );
  }
}

class ChatMessage {
  ChatMessage(this.text, this.fromUser);
  final String text;
  final bool fromUser;
}

class ChatScreen extends StatefulWidget {
  const ChatScreen({super.key});

  @override
  State<ChatScreen> createState() => _ChatScreenState();
}

class _ChatScreenState extends State<ChatScreen> {
  final List<ChatMessage> _messages = <ChatMessage>[];
  final TextEditingController _controller = TextEditingController();
  final ScrollController _scroll = ScrollController();
  bool _busy = false;

  @override
  void initState() {
    super.initState();
    _messages.add(ChatMessage(
      'أهلاً بيك في MH AI\nأنا مساعدك الذكي. اطلب مني تلخيص، ترجمة، أو كتابة رسالة — وأنا أنفذ.',
      false,
    ));
  }

  @override
  void dispose() {
    _controller.dispose();
    _scroll.dispose();
    super.dispose();
  }

  void _scrollToEnd() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!_scroll.hasClients) return;
      _scroll.animateTo(
        _scroll.position.maxScrollExtent,
        duration: const Duration(milliseconds: 250),
        curve: Curves.easeOut,
      );
    });
  }

  /// Device token: the backend gives this device an account on first use and
  /// every call carries the token. Nothing here is shown to the user.
  String? _token;

  Future<String?> _ensureToken() async {
    final cached = _token;
    if (cached != null) return cached;
    try {
      final res = await http
          .post(
            Uri.parse('$apiBase/api/auth/device'),
            headers: {'Content-Type': 'application/json; charset=utf-8'},
            body: jsonEncode({'device': 'flutter-app'}),
          )
          .timeout(const Duration(seconds: 20));
      if (res.statusCode != 200) return null;
      final body = jsonDecode(utf8.decode(res.bodyBytes)) as Map<String, dynamic>;
      _token = body['token'] as String?;
    } catch (_) {
      _token = null;
    }
    return _token;
  }

  Future<void> _send(String raw) async {
    final text = raw.trim();
    if (text.isEmpty || _busy) return;
    _controller.clear();

    final history = _messages
        .map((m) => {'role': m.fromUser ? 'user' : 'assistant', 'content': m.text})
        .toList();

    setState(() {
      _messages.add(ChatMessage(text, true));
      _busy = true;
    });
    _scrollToEnd();

    try {
      final token = await _ensureToken();
      final res = await http
          .post(
            Uri.parse('$apiBase/api/chat'),
            headers: {
              'Content-Type': 'application/json; charset=utf-8',
              if (token != null) 'Authorization': 'Bearer $token',
            },
            body: jsonEncode({'message': text, 'history': history}),
          )
          .timeout(const Duration(seconds: 60));

      final body = jsonDecode(utf8.decode(res.bodyBytes)) as Map<String, dynamic>;
      if (res.statusCode != 200) {
        throw Exception(body['detail'] ?? 'HTTP ${res.statusCode}');
      }
      final reply = (body['reply'] as String?)?.trim();
      setState(() {
        _messages.add(ChatMessage(
          (reply == null || reply.isEmpty) ? 'معلش، مافيش رد.' : reply,
          false,
        ));
      });
    } catch (e) {
      setState(() {
        _messages.add(ChatMessage('معلش، حصلت مشكلة في الاتصال. جرّب تاني.', false));
      });
    } finally {
      setState(() => _busy = false);
      _scrollToEnd();
    }
  }

  Widget _bubble(ChatMessage m) {
    final isUser = m.fromUser;
    return Align(
      alignment: isUser ? Alignment.centerLeft : Alignment.centerRight,
      child: Container(
        margin: const EdgeInsets.symmetric(vertical: 5, horizontal: 12),
        padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 11),
        constraints: BoxConstraints(maxWidth: MediaQuery.of(context).size.width * 0.82),
        decoration: BoxDecoration(
          color: isUser ? gold : card,
          borderRadius: BorderRadius.only(
            topLeft: const Radius.circular(16),
            topRight: const Radius.circular(16),
            bottomLeft: Radius.circular(isUser ? 4 : 16),
            bottomRight: Radius.circular(isUser ? 16 : 4),
          ),
          border: isUser ? null : Border.all(color: line),
        ),
        child: Text(
          m.text,
          textDirection: _directionOf(m.text),
          style: TextStyle(
            color: isUser ? const Color(0xFF15130D) : ivory,
            fontSize: 15,
            height: 1.6,
            fontWeight: isUser ? FontWeight.w600 : FontWeight.w400,
          ),
        ),
      ),
    );
  }

  /// Arabic text right-to-left, Latin text left-to-right.
  TextDirection _directionOf(String s) {
    final hasArabic = RegExp(r'[\u0600-\u06FF]').hasMatch(s);
    return hasArabic ? TextDirection.rtl : TextDirection.ltr;
  }

  @override
  Widget build(BuildContext context) {
    return Directionality(
      textDirection: TextDirection.rtl,
      child: Scaffold(
        appBar: AppBar(
          backgroundColor: ink,
          elevation: 0,
          titleSpacing: 16,
          title: Row(
            children: [
              Container(
                width: 36,
                height: 36,
                decoration: BoxDecoration(
                  borderRadius: BorderRadius.circular(11),
                  gradient: const LinearGradient(
                    colors: [Color(0xFFD9B65C), Color(0xFF8E6F2A)],
                    begin: Alignment.topLeft,
                    end: Alignment.bottomRight,
                  ),
                ),
                alignment: Alignment.center,
                child: const Text('MH',
                    style: TextStyle(color: ink, fontWeight: FontWeight.w800, fontSize: 13)),
              ),
              const SizedBox(width: 10),
              const Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                mainAxisAlignment: MainAxisAlignment.center,
                children: [
                  Text('MH AI',
                      style: TextStyle(color: ivory, fontSize: 16, fontWeight: FontWeight.bold)),
                  Text('مساعدك الذكي لإنجاز كل شيء',
                      style: TextStyle(color: muted, fontSize: 11)),
                ],
              ),
            ],
          ),
        ),
        body: Column(
          children: [
            Expanded(
              child: ListView.builder(
                controller: _scroll,
                padding: const EdgeInsets.symmetric(vertical: 10),
                itemCount: _messages.length + (_busy ? 1 : 0),
                itemBuilder: (context, i) {
                  if (i == _messages.length) {
                    return Align(
                      alignment: Alignment.centerRight,
                      child: Container(
                        margin: const EdgeInsets.symmetric(vertical: 5, horizontal: 12),
                        padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 14),
                        decoration: BoxDecoration(
                          color: card,
                          borderRadius: BorderRadius.circular(16),
                          border: Border.all(color: line),
                        ),
                        child: const SizedBox(
                          width: 26,
                          height: 10,
                          child: _TypingDots(),
                        ),
                      ),
                    );
                  }
                  return _bubble(_messages[i]);
                },
              ),
            ),
            SafeArea(
              top: false,
              child: Container(
                decoration: const BoxDecoration(
                  border: Border(top: BorderSide(color: line)),
                ),
                padding: const EdgeInsets.fromLTRB(12, 8, 12, 10),
                child: Row(
                  children: [
                    Expanded(
                      child: TextField(
                        controller: _controller,
                        enabled: !_busy,
                        textInputAction: TextInputAction.send,
                        onSubmitted: _send,
                        style: const TextStyle(color: ivory, fontSize: 15),
                        decoration: InputDecoration(
                          hintText: 'اكتب رسالتك…',
                          hintStyle: const TextStyle(color: muted),
                          filled: true,
                          fillColor: const Color(0xFF1F2027),
                          contentPadding:
                              const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
                          border: OutlineInputBorder(
                            borderRadius: BorderRadius.circular(22),
                            borderSide: const BorderSide(color: line),
                          ),
                          enabledBorder: OutlineInputBorder(
                            borderRadius: BorderRadius.circular(22),
                            borderSide: const BorderSide(color: line),
                          ),
                        ),
                      ),
                    ),
                    const SizedBox(width: 8),
                    SizedBox(
                      width: 46,
                      height: 46,
                      child: ElevatedButton(
                        onPressed: _busy ? null : () => _send(_controller.text),
                        style: ElevatedButton.styleFrom(
                          backgroundColor: gold,
                          disabledBackgroundColor: gold.withValues(alpha: .45),
                          shape: const CircleBorder(),
                          padding: EdgeInsets.zero,
                        ),
                        child: const Icon(Icons.send, color: ink, size: 20),
                      ),
                    ),
                  ],
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

class _TypingDots extends StatefulWidget {
  const _TypingDots();

  @override
  State<_TypingDots> createState() => _TypingDotsState();
}

class _TypingDotsState extends State<_TypingDots> with SingleTickerProviderStateMixin {
  late final AnimationController _c =
      AnimationController(vsync: this, duration: const Duration(milliseconds: 1200))..repeat();

  @override
  void dispose() {
    _c.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return AnimatedBuilder(
      animation: _c,
      builder: (context, _) {
        return Row(
          mainAxisAlignment: MainAxisAlignment.spaceBetween,
          children: List.generate(3, (i) {
            final t = ((_c.value + i * 0.2) % 1.0);
            final opacity = 0.25 + 0.75 * (t < 0.5 ? t * 2 : (1 - t) * 2);
            return Opacity(
              opacity: opacity.clamp(0.25, 1.0),
              child: Container(
                width: 6,
                height: 6,
                decoration: const BoxDecoration(color: muted, shape: BoxShape.circle),
              ),
            );
          }),
        );
      },
    );
  }
}
