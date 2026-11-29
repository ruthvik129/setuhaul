"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { ArrowRight, LoaderCircle } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import s from "./signin.module.css";

type Step = "phone" | "code";

function normalisePhone(raw: string) {
  const digits = raw.replace(/\D/g, "");
  return digits.length > 10 ? digits.slice(-10) : digits;
}

function messageOf(e: unknown, rateLimited: string): string {
  if (e instanceof ApiError) return e.status === 429 ? rateLimited : e.message;
  return "Something went wrong. Try again.";
}

export default function SignIn() {
  const router = useRouter();
  const [step, setStep] = useState<Step>("phone");
  const [phone, setPhone] = useState("");
  const [code, setCode] = useState("");
  const [demoCode, setDemoCode] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  // A browser that already holds a session goes straight to its own page.
  useEffect(() => {
    let live = true;
    api.me().then((m) => { if (live) router.replace(m.role === "driver" ? "/driver" : "/coordinator"); }, () => undefined);
    return () => { live = false; };
  }, [router]);

  async function sendCode(e: React.FormEvent) {
    e.preventDefault();
    const n = normalisePhone(phone);
    if (n.length !== 10) return setError("Enter the 10-digit mobile number registered with SetuHaul.");
    setError("");
    setBusy(true);
    try {
      const r = await api.otpRequest(n);
      setDemoCode(r.demo_code ?? null);
      setStep("code");
    } catch (err) {
      setError(messageOf(err, "Too many codes requested. Wait a few minutes and try again."));
    } finally {
      setBusy(false);
    }
  }

  async function verify(e: React.FormEvent) {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      const me = await api.otpVerify(normalisePhone(phone), code.trim());
      router.push(me.role === "driver" ? "/driver" : "/coordinator");
    } catch (err) {
      setBusy(false);
      setError(messageOf(err, "Too many wrong codes. Wait a few minutes and request a new code."));
    }
  }

  return (
    <main className={s.page}>
      <header className={s.bar}>
        <span className={s.word}>SetuHaul</span>
        <span className={s.place}>Dock desk</span>
      </header>

      <section className={s.panel} aria-labelledby="signin-title">
        <h1 id="signin-title" className={s.title}>
          {step === "phone" ? "Sign in with your mobile number" : "Enter the 6-digit code"}
        </h1>
        <p className={s.lede}>
          {step === "phone"
            ? "Drivers see their own shipments. Coordinators see the dock chart and decisions."
            : `We sent a code to +91 ${normalisePhone(phone).replace(/(\d{5})(\d{5})/, "$1 $2")}.`}
        </p>

        {step === "phone" ? (
          <form onSubmit={sendCode} className={s.form} noValidate>
            <label htmlFor="phone" className={s.label}>Mobile number</label>
            <div className={s.phoneRow}>
              <span className={s.prefix}>+91</span>
              <input id="phone" inputMode="tel" autoComplete="tel-national" className={s.input}
                value={phone} onChange={(e) => setPhone(e.target.value)} placeholder="90000 10006"
                aria-invalid={!!error} aria-describedby={error ? "err" : undefined} />
            </div>
            <button className={s.primary} disabled={busy}>
              {busy ? <LoaderCircle className={s.spin} size={18} aria-hidden /> : null}
              {busy ? "Sending code" : "Send code"}
              {!busy && <ArrowRight size={18} aria-hidden />}
            </button>
          </form>
        ) : (
          <form onSubmit={verify} className={s.form} noValidate>
            <label htmlFor="code" className={s.label}>Code</label>
            <input id="code" inputMode="numeric" autoComplete="one-time-code" maxLength={6}
              className={`${s.input} ${s.code}`} value={code} onChange={(e) => setCode(e.target.value)}
              aria-invalid={!!error} aria-describedby={error ? "err" : undefined} autoFocus />
            <button className={s.primary} disabled={busy || code.length < 6}>
              Verify and continue <ArrowRight size={18} aria-hidden />
            </button>
            <button type="button" className={s.link} onClick={() => { setStep("phone"); setCode(""); setError(""); }}>
              Use a different number
            </button>
          </form>
        )}

        {step === "code" && demoCode && !error && <p className={s.hint}>Demo mode. The code is <b>{demoCode}</b>.</p>}

        {error && <p id="err" role="alert" className={s.error}>{error}</p>}
      </section>

      <aside className={s.demo} aria-label="Demo accounts">
        <h2 className={s.demoTitle}>Demo accounts (synthetic)</h2>
        <dl className={s.demoList}>
          <dt>Driver · Manoj Sharma</dt><dd>90000 10006</dd>
          <dt>Coordinator · Jaipur DC</dt><dd>90000 20001</dd>
        </dl>
      </aside>
    </main>
  );
}
