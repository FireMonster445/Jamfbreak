import { useEffect } from "react";
import { AnimatePresence, motion } from "motion/react";
import { ActionButton } from "./ActionButton";

const APPLE_EASE = [0.32, 0.72, 0, 1] as const;

/**
 * Shown right after a successful restore: asks the user whether the
 * device should be restarted now. Confirming asks the device (through
 * idevicerestart) to reboot — restarts never happen automatically and
 * never happen after a failed restore.
 */
export function RestartDialog({
  open,
  onClose,
  onRestart,
  deviceName,
}: {
  open: boolean;
  onClose: () => void;
  onRestart: () => void;
  deviceName?: string;
}) {
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  return (
    <AnimatePresence>
      {open && (
        <motion.div
          key="backdrop"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.35, ease: APPLE_EASE }}
          className="fixed inset-0 z-50 flex items-center justify-center p-6"
          style={{ background: "rgba(0,0,0,0.45)", backdropFilter: "blur(10px)" }}
          onClick={onClose}
        >
          <motion.div
            key="panel"
            initial={{ opacity: 0, scale: 0.94, y: 14 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.94, y: 14 }}
            transition={{ duration: 0.35, ease: APPLE_EASE }}
            className="bg-panel w-full max-w-[430px] rounded-2xl p-5 shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <h2 className="text-ink text-lg font-semibold">
              Do you want to restart the device now?
            </h2>
            <p className="text-ink-dim mt-2 text-[14px] leading-relaxed">
              The MDM settings restore completed successfully. Restarting now
              applies the restored configuration.
              {deviceName ? ` (${deviceName})` : ""}
            </p>
            <div className="mt-5 flex items-center justify-end gap-3">
              <ActionButton variant="secondary" onClick={onClose}>
                Not now
              </ActionButton>
              <ActionButton variant="primary" onClick={onRestart}>
                Restart now
              </ActionButton>
            </div>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}
