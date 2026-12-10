import { Pressable, StyleSheet, Text, View } from 'react-native';
import { Gesture, GestureDetector } from 'react-native-gesture-handler';
import Animated, { interpolate, runOnJS, useAnimatedStyle, useSharedValue, withSpring, withTiming } from 'react-native-reanimated';

import type { Job } from '@/api/types';
import { radius, spacing, useTheme } from '@/theme';
import { ScoreBadge } from './ScoreBadge';

const THRESHOLD = 110;
const OFFSCREEN = 600;

interface Props {
  job: Job;
  onSwipe: (job: Job, direction: 'left' | 'right') => void;
  onOpen: (job: Job) => void;
}

export function SwipeableJobCard({ job, onSwipe, onOpen }: Props) {
  const t = useTheme();
  const x = useSharedValue(0);

  const pan = Gesture.Pan()
    .activeOffsetX([-15, 15])
    .failOffsetY([-12, 12])
    .onUpdate((e) => {
      x.value = e.translationX;
    })
    .onEnd((e) => {
      if (Math.abs(e.translationX) > THRESHOLD) {
        const direction = e.translationX > 0 ? 'right' : 'left';
        x.value = withTiming(direction === 'right' ? OFFSCREEN : -OFFSCREEN, { duration: 180 }, (finished) => {
          if (finished) runOnJS(onSwipe)(job, direction);
        });
      } else {
        x.value = withSpring(0);
      }
    });

  const cardStyle = useAnimatedStyle(() => ({
    transform: [{ translateX: x.value }, { rotate: `${interpolate(x.value, [-OFFSCREEN, OFFSCREEN], [-8, 8])}deg` }],
  }));
  const rightHint = useAnimatedStyle(() => ({ opacity: interpolate(x.value, [0, THRESHOLD], [0, 1], 'clamp') }));
  const leftHint = useAnimatedStyle(() => ({ opacity: interpolate(x.value, [-THRESHOLD, 0], [1, 0], 'clamp') }));

  return (
    <View style={styles.wrap}>
      <Animated.View style={[styles.hint, styles.hintLeft, { backgroundColor: t.success }, rightHint]}>
        <Text style={styles.hintText}>★ Garder</Text>
      </Animated.View>
      <Animated.View style={[styles.hint, styles.hintRight, { backgroundColor: t.textMuted }, leftHint]}>
        <Text style={styles.hintText}>Archiver</Text>
      </Animated.View>
      <GestureDetector gesture={pan}>
        <Animated.View style={cardStyle}>
          <Pressable
            onPress={() => onOpen(job)}
            accessibilityRole="button"
            accessibilityLabel={`${job.title}, ${job.company}`}
            style={[styles.card, { backgroundColor: t.surface, borderColor: t.border }]}
          >
            <View style={styles.row}>
              <Text style={[styles.title, { color: t.text }]} numberOfLines={2}>
                {job.title}
              </Text>
              <ScoreBadge score={job.score} />
            </View>
            <Text style={[styles.company, { color: t.primary }]} numberOfLines={1}>
              {job.company}
            </Text>
            <Text style={[styles.meta, { color: t.textMuted }]} numberOfLines={1}>
              {[job.location, job.employment_type?.replace('_', ' '), job.salary].filter(Boolean).join(' · ') || job.source}
            </Text>
          </Pressable>
        </Animated.View>
      </GestureDetector>
    </View>
  );
}

const styles = StyleSheet.create({
  wrap: { marginHorizontal: spacing.lg, marginVertical: spacing.sm },
  card: { borderRadius: radius.lg, borderWidth: StyleSheet.hairlineWidth, padding: spacing.lg, gap: spacing.xs },
  row: { flexDirection: 'row', alignItems: 'flex-start', justifyContent: 'space-between', gap: spacing.md },
  title: { flex: 1, fontSize: 17, fontWeight: '700' },
  company: { fontSize: 14, fontWeight: '600' },
  meta: { fontSize: 13 },
  hint: { position: 'absolute', top: 0, bottom: 0, width: '50%', borderRadius: radius.lg, justifyContent: 'center', paddingHorizontal: spacing.xl },
  hintLeft: { left: 0, alignItems: 'flex-start' },
  hintRight: { right: 0, alignItems: 'flex-end' },
  hintText: { color: '#fff', fontWeight: '700' },
});
