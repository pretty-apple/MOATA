import { useOffer } from '../offer/watch';
import { useDuty } from '../shift/provider';
import { alertsOf } from './alerts';

export function useAlerts() {
  const { me, error, locationProblem } = useDuty().state;
  const { current, notice } = useOffer();
  return alertsOf({ me, current, error, locationProblem, notice });
}
