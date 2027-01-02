import { useEffect, useState } from 'react';
import { AccessibilityInfo } from 'react-native';

export function useStill() {
  const [isStill, setStill] = useState(false);
  useEffect(() => {
    void AccessibilityInfo.isReduceMotionEnabled().then(setStill, () => {});
    const watch = AccessibilityInfo.addEventListener('reduceMotionChanged', setStill);
    return () => watch.remove();
  }, []);
  return isStill;
}
