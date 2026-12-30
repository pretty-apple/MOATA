import { createContext } from 'react';

import { color } from './theme';

export const Theme = createContext({ primary: color.primary, text: color.primaryText, tint: color.tint, field: color.field, fieldLine: color.border, badge: '' });
