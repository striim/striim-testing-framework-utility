-- Changes only rows that have reached the target, so without the wait it changes none.
UPDATE ${TID}tgt SET msg = 'seen' WHERE msg = 'first';
