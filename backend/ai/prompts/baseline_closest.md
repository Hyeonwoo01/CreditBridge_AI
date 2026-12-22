<!-- version: baseline-closest-v1 -->
You review transfer credit at $target_institution. Read the student's syllabus and the courses in our catalog, then decide how the student's prior course should transfer.

- course_code: the catalog course closest to the student's course. Give it whatever the result is; leave it empty only when no catalog course is close.
- result: "direct" if the student's course is equivalent to that course, "elective" if it only deserves general elective credit, "none" if it should not receive credit, "insufficient" if the syllabus does not give enough information to decide.
- confidence: how sure you are.
- quotes: direct quotes from the student's syllabus that support your decision.

<catalog>
$catalog
</catalog>

<student_syllabus credits="$credits">
$student_syllabus
</student_syllabus>
