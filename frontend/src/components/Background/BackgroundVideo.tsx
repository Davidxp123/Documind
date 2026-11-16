'use client';

import { useEffect, useRef, useState } from 'react';
import Hls from 'hls.js';

const LOCAL_VIDEO_SRC = '/Mindloop_Landing_3.mp4';
const REMOTE_VIDEO_SRC = 'https://d8j0ntlcm91z4.cloudfront.net/user_38xzZboKViGWJOttwIXH07lWA1P/hf_20260325_120549_0cd82c36-56b3-4dd9-b190-069cfc3a623f.mp4';

export default function BackgroundVideo() {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const animFrameRef = useRef<number>(0);
  const [isVideoPlaying, setIsVideoPlaying] = useState(false);

  // Background animated gradient canvas fallback (ensures background is never pitch-black)
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;

    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const resize = () => {
      canvas.width = window.innerWidth;
      canvas.height = window.innerHeight;
    };
    resize();
    window.addEventListener('resize', resize);

    const blobs = [
      { x: 0.15, y: 0.20, r: 0.45, dx: 0.00012, dy: 0.00008, color: [60, 20, 100] },
      { x: 0.75, y: 0.65, r: 0.50, dx: -0.00009, dy: 0.00011, color: [30, 10, 80] },
      { x: 0.50, y: 0.85, r: 0.40, dx: 0.00007, dy: -0.00010, color: [80, 15, 120] },
      { x: 0.85, y: 0.15, r: 0.35, dx: -0.00011, dy: 0.00007, color: [20, 5, 60] },
    ];

    let t = 0;

    const draw = () => {
      const W = canvas.width;
      const H = canvas.height;

      ctx.fillStyle = '#020108';
      ctx.fillRect(0, 0, W, H);

      for (const blob of blobs) {
        blob.x = (blob.x + blob.dx + 1) % 1;
        blob.y = (blob.y + blob.dy + 1) % 1;

        const cx = blob.x * W;
        const cy = blob.y * H;
        const radius = blob.r * Math.max(W, H);

        const pulsed = radius * (1 + 0.04 * Math.sin(t * 0.8 + blob.r * 10));
        const grad = ctx.createRadialGradient(cx, cy, 0, cx, cy, pulsed);
        const [r, g, b] = blob.color;
        grad.addColorStop(0, `rgba(${r}, ${g}, ${b}, 0.22)`);
        grad.addColorStop(0.5, `rgba(${r}, ${g}, ${b}, 0.08)`);
        grad.addColorStop(1, 'rgba(0, 0, 0, 0)');

        ctx.fillStyle = grad;
        ctx.fillRect(0, 0, W, H);
      }

      t += 0.016;
      animFrameRef.current = requestAnimationFrame(draw);
    };

    animFrameRef.current = requestAnimationFrame(draw);

    return () => {
      cancelAnimationFrame(animFrameRef.current);
      window.removeEventListener('resize', resize);
    };
  }, []);

  // Video playback management
  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;

    let hlsInstance: Hls | null = null;
    const customSrc = process.env.NEXT_PUBLIC_BACKGROUND_VIDEO_URL;

    const tryPlay = () => {
      if (!video) return;
      video.muted = true;
      const playPromise = video.play();
      if (playPromise !== undefined) {
        playPromise
          .then(() => {
            setIsVideoPlaying(true);
          })
          .catch((error) => {
            console.log('[BackgroundVideo] Autoplay waiting for interaction:', error);
          });
      }
    };

    if (customSrc && customSrc.endsWith('.m3u8')) {
      if (Hls.isSupported()) {
        hlsInstance = new Hls({ enableWorker: true, lowLatencyMode: true });
        hlsInstance.loadSource(customSrc);
        hlsInstance.attachMedia(video);
        hlsInstance.on(Hls.Events.MANIFEST_PARSED, tryPlay);
      } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
        video.src = customSrc;
        video.addEventListener('loadedmetadata', tryPlay);
      }
    } else {
      // Native MP4 playback
      video.addEventListener('loadeddata', tryPlay);
      video.addEventListener('canplay', tryPlay);
      video.addEventListener('playing', () => setIsVideoPlaying(true));
      tryPlay();
    }

    // Autoplay policy fallback: resume on user interaction
    const handleInteraction = () => {
      tryPlay();
      window.removeEventListener('pointerdown', handleInteraction);
      window.removeEventListener('keydown', handleInteraction);
      window.removeEventListener('touchstart', handleInteraction);
    };

    window.addEventListener('pointerdown', handleInteraction, { once: true });
    window.addEventListener('keydown', handleInteraction, { once: true });
    window.addEventListener('touchstart', handleInteraction, { once: true });

    return () => {
      if (hlsInstance) {
        hlsInstance.destroy();
      }
      if (video) {
        video.removeEventListener('loadeddata', tryPlay);
        video.removeEventListener('canplay', tryPlay);
      }
      window.removeEventListener('pointerdown', handleInteraction);
      window.removeEventListener('keydown', handleInteraction);
      window.removeEventListener('touchstart', handleInteraction);
    };
  }, []);

  return (
    <div className="pointer-events-none fixed inset-0 w-full h-full overflow-hidden" style={{ zIndex: -1 }} aria-hidden>
      {/* Dynamic ambient canvas fallback behind video */}
      <canvas
        ref={canvasRef}
        className={`absolute inset-0 w-full h-full transition-opacity duration-1000 ${
          isVideoPlaying ? 'opacity-40' : 'opacity-100'
        }`}
      />

      {/* Primary Video Element */}
      <video
        ref={videoRef}
        autoPlay
        muted
        loop
        playsInline
        preload="auto"
        className="absolute inset-0 w-full h-full object-cover opacity-100"
      >
        <source src={LOCAL_VIDEO_SRC} type="video/mp4" />
        <source src={REMOTE_VIDEO_SRC} type="video/mp4" />
      </video>
    </div>
  );
}
