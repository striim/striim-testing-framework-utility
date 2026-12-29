-- Runs on the target. It changes only rows that have arrived, so without the wait it changes none.
UPDATE ${TID}tgt SET msg = 'seen' WHERE msg LIKE 'first-%';
